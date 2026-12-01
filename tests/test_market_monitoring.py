from datetime import UTC, datetime, timedelta
from threading import Event

import httpx
import pytest

from capital_compass.core.schemas import QuoteArgs
from capital_compass.data.finance import FinanceStore
from capital_compass.data.history import History
from capital_compass.integrations.market import EconomicArgs, FilingsArgs, SECProvider, economics
from capital_compass.runtime.cancellation import RunControl
from capital_compass.services.monitoring import Monitor


@pytest.fixture
def store(tmp_path):
    return FinanceStore(History(tmp_path / "monitor.sqlite3"))


class Market:
    close = 120
    quality = "historical"
    stamp = "2026-01-01T16:00:00-05:00"
    fail_quote = False
    fail_earnings = False
    def __init__(self):
        self.articles = [{"title": "Original", "url": "https://example.com/one",
                          "published_at": "2026-01-01"}]

    def quote(self, symbol):
        if self.fail_quote:
            raise ValueError("Quote unavailable")
        return {"symbol": symbol, "close": self.close, "currency": "USD",
                "price_as_of": self.stamp, "data_quality": self.quality}

    def fundamentals(self, symbol):
        if self.fail_earnings:
            raise ValueError("Earnings unavailable")
        return {"earnings_timestamp": (datetime.now(UTC) + timedelta(days=3)).timestamp()}

    def news(self, symbol):
        return {"articles": self.articles}


def test_monitor_threshold_crossings_are_deduplicated_and_persisted(store):
    store.put("monitor_settings", {
        "watchlist": [{"symbol": "VTI", "above": "110", "below": "90",
                       "earnings": True, "news": True, "change_percent": "5"}],
    })
    market = Market()
    monitor = Monitor(store, market)
    first = monitor.run()
    assert first["status"] == "completed"
    assert {event["type"] for event in first["events"]} == {"price_above", "estimated_earnings"}
    assert monitor.run()["events"] == []
    market.close = 100
    market.stamp = "2026-01-02T16:00:00-05:00"
    market.articles = [*market.articles, {"title": "New", "url": "https://example.com/two"}]
    second = monitor.run()
    assert {event["type"] for event in second["events"]} == {"price_change", "company_news"}
    market.close = 120
    market.stamp = "2026-01-03T16:00:00-05:00"
    reopened = Monitor(FinanceStore(History(store.history.path)), market)
    assert "price_above" in {event["type"] for event in reopened.run()["events"]}
    assert len(store.journal("monitor")) == 4


def test_stale_data_suppresses_alerts_and_failures_are_explicit(store):
    store.put("monitor_settings", {"watchlist": [{"symbol": "VTI", "above": 110}]})
    market = Market()
    market.quality = "stale"
    result = Monitor(store, market).run()
    assert result["events"] == []
    assert result["errors"][0]["error"].startswith("Stale price")
    market.fail_quote = True
    result = Monitor(store, market).run()
    assert result["status"] == "failed"
    assert result["quotes"] == {}
    assert result["errors"][0]["error_type"] == "ValueError"
    assert store.get("monitor_state")["data"]["next_due"]


def test_earnings_failure_does_not_discard_successful_price(store):
    store.put("monitor_settings", {"watchlist": [{"symbol": "VTI", "above": 110}]})
    market = Market()
    market.fail_earnings = True
    result = Monitor(store, market).run()
    assert result["status"] == "partial"
    assert result["quotes"]["VTI"]["close"] == 120
    assert result["events"][0]["type"] == "price_above"
    assert result["errors"][0]["tool"] == "earnings"


def test_monitor_default_disabled_and_cannot_overlap(store):
    monitor = Monitor(store)
    assert monitor.settings().enabled is False
    with pytest.raises(ValueError, match="Configure"):
        monitor.run()
    assert monitor.lock.acquire(blocking=False)
    try:
        with pytest.raises(ValueError, match="already running"):
            monitor.run()
    finally:
        monitor.lock.release()
    monitor.start()
    monitor.stop()
    assert monitor.thread is not None and not monitor.thread.is_alive()


def test_sec_contact_required_and_official_records_normalized(monkeypatch):
    with pytest.raises(ValueError, match="SEC_USER_AGENT"):
        SECProvider("").filings(FilingsArgs(symbol="NVDA"))
    seen = []
    def get(self, url):
        seen.append(url)
        if url.endswith("company_tickers.json"):
            return {"0": {"ticker": "NVDA", "cik_str": 1045810, "title": "NVIDIA"}}
        if "companyfacts" in url:
            return {"facts": {"us-gaap": {"Assets": {"label": "Assets", "units": {
                "USD": [{"val": 1000, "end": "2026-01-01", "filed": "2026-02-01",
                         "accn": "0001-26-000001"}],
            }}}}}
        return {"filings": {"recent": {
            "form": ["10-K", "8-K"], "accessionNumber": ["0001-26-000001", "0001-26-000002"],
            "primaryDocument": ["annual.htm", "event.htm"],
            "filingDate": ["2026-02-01", "2026-02-02"],
            "reportDate": ["2026-01-01", "2026-02-02"],
        }}}
    monkeypatch.setattr(SECProvider, "_get", get)
    sec = SECProvider("CapitalCompass contact@example.com")
    result = sec.filings(FilingsArgs(symbol="nvda"))
    assert len(result["filings"]) == 1
    assert result["filings"][0]["url"].endswith("/1045810/000126000001/annual.htm")
    assert result["provider"] == "SEC EDGAR"
    facts = sec.facts(QuoteArgs(symbol="NVDA"))
    assert facts["metrics"]["Assets"]["units"]["USD"][0]["val"] == 1000
    assert any("companyfacts/CIK0001045810.json" in url for url in seen)


def test_fred_series_whitelist_and_missing_observations(monkeypatch):
    class Client:
        def __init__(self, **kwargs):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def get(self, url, params):
            assert params["id"] == "UNRATE"
            return httpx.Response(200, text="observation_date,UNRATE\n2026-01-01,4.0\n"
                                  "2026-02-01,.\n", request=httpx.Request("GET", url))
    monkeypatch.setattr("capital_compass.integrations.market.httpx.Client", Client)
    result = economics(EconomicArgs(indicator="UNRATE"))
    assert result["observations"] == [{"date": "2026-01-01", "value": 4.0}]


def test_tool_timeout_does_not_wait_for_blocking_operation():
    gate = Event()
    try:
        with pytest.raises(TimeoutError, match="execution timeout"):
            RunControl().call(lambda: gate.wait(2), timeout_seconds=.01)
    finally:
        gate.set()
