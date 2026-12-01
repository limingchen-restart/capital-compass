"""Opt-in, local scheduled monitoring; never trades or silently invents unavailable data."""

import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partial
from threading import Event, Lock, Thread

import httpx
from yfinance.exceptions import YFException

from capital_compass.data.finance import FinanceStore, MonitorSettings
from capital_compass.integrations.market import MarketProvider, YahooProvider
from capital_compass.runtime.tool_executor import execute_read
from capital_compass.services.calculations import portfolio

logger = logging.getLogger(__name__)


class Monitor:
    def __init__(self, store: FinanceStore, market: MarketProvider | None = None):
        self.store = store
        self.market = market or YahooProvider()
        self.lock = Lock()
        self.stop_event = Event()
        self.thread: Thread | None = None

    def settings(self) -> MonitorSettings:
        saved = self.store.get("monitor_settings")
        return MonitorSettings.model_validate(saved["data"]) if saved else MonitorSettings()

    def start(self):
        if self.thread is not None:
            raise ValueError("Monitoring scheduler is already started.")
        self.thread = Thread(target=self._schedule, name="capital-compass-monitor", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=45)
            if self.thread.is_alive():
                logger.warning("Monitor shutdown awaits an in-flight public data request.")

    def _schedule(self):
        while not self.stop_event.wait(15):
            try:
                settings = self.settings()
                if not settings.enabled:
                    continue
                saved = self.store.get("monitor_state")
                next_due = saved["data"].get("next_due") if saved else None
                if next_due and datetime.fromisoformat(next_due) > datetime.now(UTC):
                    continue
                self.run(wait=False)
            except (ValueError, httpx.HTTPError, YFException, sqlite3.Error, TimeoutError) as exc:
                logger.error("Scheduled monitoring failed error_type=%s", type(exc).__name__)

    def run(self, *, wait: bool = False) -> dict:
        if not self.lock.acquire(blocking=wait):
            raise ValueError("Monitoring is already running.")
        try:
            return self._run()
        finally:
            self.lock.release()

    def _run(self) -> dict:
        settings = self.settings()
        if not settings.watchlist and not settings.portfolio_review:
            raise ValueError("Configure a watchlist or portfolio review before running monitoring.")
        now = datetime.now(UTC)
        old = self.store.get("monitor_state")
        previous = old["data"].get("symbols", {}) if old else {}
        next_state = {"next_due": (now + timedelta(
            minutes=settings.interval_minutes
        )).isoformat(), "symbols": dict(previous)}
        # Persist dispatch before network work, so an outage/restart does not cause a tight retry.
        self.store.put("monitor_state", next_state)
        symbols = {item.symbol for item in settings.watchlist}
        records = None
        errors = []
        if settings.portfolio_review:
            try:
                records = self.store.records()
                symbols.update(lot.symbol.upper() for lot in records.lots)
            except ValueError as exc:
                errors.append({"tool": "portfolio_review", "error": str(exc)})

        def inspect(symbol):
            failures = []
            def read(kind, operation):
                try:
                    return execute_read(operation)
                except (ValueError, httpx.HTTPError, YFException, TimeoutError) as exc:
                    logger.warning("Monitoring symbol=%s error_type=%s", symbol, type(exc).__name__)
                    failures.append({
                        "symbol": symbol, "tool": kind,
                        "error": "Public market data unavailable or invalid.",
                        "error_type": type(exc).__name__,
                    })
                    return None

            quote = read("quote", partial(self.market.quote, symbol))
            if quote is None:
                return symbol, None, None, None, failures
            watch = next((item for item in settings.watchlist if item.symbol == symbol), None)
            fundamentals = read("earnings", partial(self.market.fundamentals, symbol)
                                ) if watch and watch.earnings else None
            news = read("news", partial(self.market.news, symbol)) if watch and watch.news else None
            return symbol, quote, fundamentals, news, failures

        quotes, events = {}, []
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="monitor-data") as pool:
            results = list(pool.map(inspect, sorted(symbols)))
        for symbol, quote, fundamentals, news, failures in results:
            errors.extend(failures)
            if quote is None:
                continue
            quotes[symbol] = quote
            old_symbol = previous.get(symbol, {})
            current = {"close": quote["close"], "price_as_of": quote["price_as_of"]}
            watch = next((item for item in settings.watchlist if item.symbol == symbol), None)
            if quote.get("data_quality") == "stale":
                errors.append({"symbol": symbol, "error": "Stale price; alerts suppressed."})
                continue
            if watch:
                price = Decimal(str(quote["close"]))
                above = watch.above is not None and price >= watch.above
                below = watch.below is not None and price <= watch.below
                for kind, triggered in (("above", above), ("below", below)):
                    current[kind] = triggered
                    if triggered and not old_symbol.get(kind):
                        events.append({"symbol": symbol, "type": f"price_{kind}",
                                       "price": str(price), "price_as_of": quote["price_as_of"]})
                prior = old_symbol.get("close")
                if watch.change_percent is not None and prior and (
                    old_symbol.get("price_as_of") != quote["price_as_of"]
                ):
                    change = (price / Decimal(str(prior)) - 1) * 100
                    if abs(change) >= watch.change_percent:
                        events.append({"symbol": symbol, "type": "price_change",
                                       "percent_since_previous_check": str(change),
                                       "price_as_of": quote["price_as_of"]})
                if fundamentals:
                    timestamp = fundamentals.get("earnings_timestamp")
                    if isinstance(timestamp, (int, float)):
                        event_at = datetime.fromtimestamp(timestamp, UTC)
                        current["earnings_date"] = event_at.date().isoformat()
                        if now <= event_at <= now + timedelta(days=7) and (
                            old_symbol.get("earnings_notified") != current["earnings_date"]
                        ):
                            current["earnings_notified"] = current["earnings_date"]
                            events.append({"symbol": symbol, "type": "estimated_earnings",
                                           "estimated_at": event_at.isoformat(),
                                           "limitation": "Provider estimate; verify company calendar."})
                        else:
                            current["earnings_notified"] = old_symbol.get("earnings_notified")
                    else:
                        errors.append({"symbol": symbol, "tool": "earnings",
                                       "error": "Estimated earnings date is unknown."})
                if news:
                    articles = news.get("articles", [])
                    urls = [item["url"] for item in articles if item.get("url")]
                    if old_symbol.get("news_urls") is not None:
                        events.extend({"symbol": symbol, "type": "company_news", **item}
                                      for item in articles if item.get("url") and
                                      item["url"] not in old_symbol["news_urls"])
                    current["news_urls"] = urls
            next_state["symbols"][symbol] = current
        review = None
        if records is not None:
            try:
                review = portfolio(records, quotes)
                profile = records.profile
                review["monthly_surplus"] = str(profile.monthly_income - profile.monthly_expenses
                                               ) if profile and profile.monthly_income is not None \
                    and profile.monthly_expenses is not None else None
                if Decimal(review["largest_position_weight"]) > Decimal("0.25"):
                    events.append({"type": "concentration_review",
                                   "largest_position_weight": review["largest_position_weight"],
                                   "limitation": "25% review threshold, not a suitability determination."})
                if review["monthly_surplus"] is not None and Decimal(
                    review["monthly_surplus"]
                ) < 0:
                    events.append({"type": "negative_cash_flow",
                                   "monthly_surplus": review["monthly_surplus"]})
                review["goals_due_within_year"] = [
                    goal.model_dump(mode="json") for goal in records.goals
                    if now.date() <= goal.target_date <= (now + timedelta(days=365)).date()
                ]
            except ValueError as exc:
                errors.append({"tool": "portfolio_review", "error": str(exc)})
        status = "partial" if errors and (quotes or review) else "failed" if errors else "completed"
        report = {
            "status": status, "created_at": now.isoformat(), "events": events,
            "quotes": quotes, "portfolio_review": review, "errors": errors,
            "limitations": [
                "Read-only checks run only while the local server is running.",
                "Historical closing prices; not real-time alerts or trade instructions.",
                "News notifications report new links, not verified materiality or sentiment.",
            ],
        }
        self.store.append("monitor", report)
        self.store.put("monitor_state", next_state)
        return report
