"""Public-data adapters. No personal records are accepted by these services."""

import csv
import io
import math
import time
from datetime import UTC, date, datetime
from threading import Lock
from typing import Literal, Protocol

import httpx
import yfinance as yf
from pydantic import Field, model_validator

from capital_compass.core.schemas import QuoteArgs, StrictModel
from capital_compass.integrations import tools


class HistoryArgs(QuoteArgs):
    start: date
    end: date

    @model_validator(mode="after")
    def dates(self):
        if not self.start < self.end <= date.today():
            raise ValueError("History requires start < end <= today (end is exclusive).")
        if (self.end - self.start).days > 3653:
            raise ValueError("History is limited to ten years.")
        return self


class StatementsArgs(QuoteArgs):
    period: Literal["annual", "quarterly"] = "annual"


class FilingsArgs(QuoteArgs):
    form: Literal["10-K", "10-Q", "8-K", "20-F", "13F-HR"] = "10-K"
    limit: int = Field(default=5, ge=1, le=10)


class EconomicArgs(StrictModel):
    indicator: Literal["CPIAUCSL", "FEDFUNDS", "UNRATE", "GDP", "DGS10"]


class MarketProvider(Protocol):
    def quote(self, symbol: str) -> dict: ...
    def history(self, args: HistoryArgs) -> dict: ...
    def fundamentals(self, symbol: str) -> dict: ...
    def statements(self, args: StatementsArgs) -> dict: ...
    def news(self, symbol: str) -> dict: ...


def finite(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return value if math.isfinite(value) else None
    return str(value)[:1000]


def provenance(symbol: str, *, provider="Yahoo Finance") -> dict:
    return {
        "symbol": symbol.upper(), "provider": provider,
        "retrieved_at": datetime.now(UTC).isoformat(),
        "timezone": "UTC", "data_quality": "provider_reported",
    }


class YahooProvider:
    def quote(self, symbol: str) -> dict:
        return tools.quote(symbol)

    def history(self, args: HistoryArgs) -> dict:
        ticker = yf.Ticker(args.symbol)
        frame = ticker.history(
            start=args.start.isoformat(), end=args.end.isoformat(),
            auto_adjust=False, raise_errors=True, timeout=30,
        )
        if frame.empty:
            raise ValueError("No historical prices available.")
        points = []
        for timestamp, row in frame.iterrows():
            close = float(row["Close"])
            if not math.isfinite(close) or close <= 0:
                raise ValueError("Invalid historical price.")
            points.append({
                "date": timestamp.isoformat(), "close": close,
                "dividend": finite(float(row["Dividends"])),
                "split": finite(float(row["Stock Splits"])),
            })
        return {
            **provenance(args.symbol), "currency": ticker.history_metadata.get("currency"),
            "prices": points, "data_kind": "historical",
            "limitations": ["Unadjusted closes; dividends and splits reported separately."],
        }

    def fundamentals(self, symbol: str) -> dict:
        info = yf.Ticker(symbol).get_info()
        keys = (
            "longName", "quoteType", "currency", "sector", "industry", "marketCap",
            "trailingPE", "forwardPE", "priceToSalesTrailing12Months", "revenueGrowth",
            "earningsGrowth", "totalRevenue", "freeCashflow", "totalDebt", "totalCash",
            "sharesOutstanding", "trailingEps", "dividendYield", "beta",
            "annualReportExpenseRatio", "totalAssets", "fundFamily",
        )
        metrics = {key: finite(info.get(key)) for key in keys}
        if not any(value is not None for value in metrics.values()):
            raise ValueError("Company/fund fundamentals are unavailable.")
        return {
            **provenance(symbol), "metrics": metrics,
            "earnings_timestamp": info.get("earningsTimestamp"),
            "data_as_of": None, "url": f"https://finance.yahoo.com/quote/{symbol}/",
            "limitations": ["Mixed reporting periods; missing metrics are unknown, not zero.",
                             "Retrieval time is not the effective date of fundamentals."],
        }

    def statements(self, args: StatementsArgs) -> dict:
        ticker = yf.Ticker(args.symbol)
        quarterly = args.period == "quarterly"
        frames = {
            "income": ticker.quarterly_income_stmt if quarterly else ticker.income_stmt,
            "balance": ticker.quarterly_balance_sheet if quarterly else ticker.balance_sheet,
            "cashflow": ticker.quarterly_cashflow if quarterly else ticker.cashflow,
        }
        output = {}
        for name, frame in frames.items():
            output[name] = [
                {"period_end": column.date().isoformat(),
                 "metrics": {str(key): finite(float(value)) for key, value in
                             frame[column].items()}}
                for column in list(frame.columns)[:4]
            ]
        if not any(output.values()):
            raise ValueError("Financial statements unavailable for this instrument.")
        return {**provenance(args.symbol), "statements": output,
                "limitations": ["Provider-normalized statements; verify official filings."]}

    def news(self, symbol: str) -> dict:
        articles = yf.Ticker(symbol).get_news(count=10)
        result = []
        for article in articles:
            item = article.get("content", article)
            result.append({
                "title": item.get("title"), "published_at": item.get("pubDate"),
                "url": (item.get("canonicalUrl") or {}).get("url") or item.get("link"),
                "summary": str(item.get("summary") or "")[:3000],
            })
        if not result:
            raise ValueError("No company news available.")
        return {**provenance(symbol), "articles": result,
                "limitations": ["News is untrusted external content, not verified fact."]}


class SECProvider:
    _lock = Lock()
    _last_request = 0.0

    def __init__(self, user_agent: str):
        self.user_agent = user_agent

    def _get(self, url: str) -> dict:
        if "@" not in self.user_agent or len(self.user_agent) > 200:
            raise ValueError("Configure SEC_USER_AGENT with application name and contact email.")
        with self._lock:
            delay = 0.2 - (time.monotonic() - SECProvider._last_request)
            if delay > 0:
                time.sleep(delay)
            try:
                with httpx.Client(timeout=30, headers={"User-Agent": self.user_agent}) as client:
                    response = client.get(url)
                    response.raise_for_status()
                    return response.json()
            finally:
                SECProvider._last_request = time.monotonic()

    def _company(self, symbol: str) -> dict:
        companies = self._get("https://www.sec.gov/files/company_tickers.json")
        company = next(
            (row for row in companies.values() if row["ticker"].upper() == symbol.upper()),
            None,
        )
        if company is None:
            raise ValueError("SEC company ticker not found (funds may not have company filings).")
        return company

    def facts(self, args: QuoteArgs) -> dict:
        company = self._company(args.symbol)
        cik = int(company["cik_str"])
        url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
        data = self._get(url)
        gaap = data["facts"].get("us-gaap", {})
        metrics = {}
        for name in (
            "RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues",
            "NetIncomeLoss", "Assets", "Liabilities", "EarningsPerShareDiluted",
            "NetCashProvidedByUsedInOperatingActivities",
        ):
            fact = gaap.get(name)
            if fact:
                metrics[name] = {
                    "label": fact["label"],
                    "units": {unit: sorted(values, key=lambda row: row.get("filed", ""),
                                          reverse=True)[:8]
                              for unit, values in fact["units"].items()},
                }
        if not metrics:
            raise ValueError("Supported SEC company facts unavailable.")
        return {**provenance(args.symbol, provider="SEC EDGAR"),
                "company": company["title"], "metrics": metrics, "url": url,
                "limitations": [
                    "Reported XBRL facts may overlap periods or include restatements.",
                    "Use start/end, units, accession and filing dates; do not sum overlapping facts.",
                ]}

    def filings(self, args: FilingsArgs) -> dict:
        company = self._company(args.symbol)
        cik = int(company["cik_str"])
        url = f"https://data.sec.gov/submissions/CIK{cik:010d}.json"
        data = self._get(url)
        recent = data["filings"]["recent"]
        filings = []
        for index, form in enumerate(recent["form"]):
            if form != args.form:
                continue
            accession = recent["accessionNumber"][index]
            document = recent["primaryDocument"][index]
            filings.append({
                "form": form, "filed_at": recent["filingDate"][index],
                "report_date": recent["reportDate"][index], "accession": accession,
                "url": f"https://www.sec.gov/Archives/edgar/data/{cik}/"
                       f"{accession.replace('-', '')}/{document}",
            })
            if len(filings) == args.limit:
                break
        return {**provenance(args.symbol, provider="SEC EDGAR"),
                "company": company["title"], "filings": filings, "url": url,
                "limitations": ["Recent submission index only; open the cited filings to verify."]}


def economics(args: EconomicArgs) -> dict:
    url = "https://fred.stlouisfed.org/graph/fredgraph.csv"
    with httpx.Client(timeout=30) as client:
        response = client.get(url, params={
            "id": args.indicator, "cosd": f"{date.today().year - 3}-01-01",
        })
        response.raise_for_status()
    rows = list(csv.DictReader(io.StringIO(response.text)))
    observations = []
    for row in rows:
        value = row.get(args.indicator)
        if value in {None, ".", ""}:
            continue
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("FRED returned non-finite observation.")
        observations.append({"date": row.get("DATE") or row.get("observation_date"),
                             "value": number})
    if not observations:
        raise ValueError("Economic indicator data unavailable.")
    return {
        "provider": "FRED", "indicator": args.indicator,
        "retrieved_at": datetime.now(UTC).isoformat(),
        "observations": observations[-36:],
        "url": f"https://fred.stlouisfed.org/series/{args.indicator}",
        "limitations": ["Series-specific units and frequency; observations can be revised.",
                         "CPI is an index, not an inflation rate; GDP is billions of dollars."],
    }
