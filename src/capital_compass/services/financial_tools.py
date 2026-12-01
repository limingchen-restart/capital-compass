"""Finance-specific read operations and their typed registry."""

import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from pydantic import Field

from capital_compass.configuration.config import Settings
from capital_compass.core.schemas import EmptyArgs, QuoteArgs, StrictModel
from capital_compass.data.finance import FinanceStore
from capital_compass.integrations.market import (
    EconomicArgs,
    FilingsArgs,
    HistoryArgs,
    MarketProvider,
    SECProvider,
    StatementsArgs,
    YahooProvider,
    economics,
)
from capital_compass.runtime.cancellation import RunControl
from capital_compass.runtime.tool_executor import ReadExecutor, ReadOperation
from capital_compass.services import calculations


class JournalArgs(StrictModel):
    limit: int = Field(default=10, ge=1, le=20)

class TransactionsArgs(JournalArgs):
    symbol: str | None = Field(default=None, pattern=r"^[A-Za-z0-9^][A-Za-z0-9.^=-]{0,19}$")

@dataclass(frozen=True)
class FinancialTool:
    description: str
    schema: type[StrictModel]
    operation: Callable
    personal: bool = False
    market: bool = False


class FinancialTools:
    def __init__(self, store: FinanceStore, settings: Settings,
                 provider: MarketProvider | None = None):
        self.store = store
        self.market = provider or YahooProvider()
        sec = SECProvider(settings.sec_user_agent)
        self.tools = {
            "get_financial_context": FinancialTool(
                "Read saved manual profile, accounts, assets, liabilities, goals and all open "
                "holding lots from the Financial workspace. Does not fetch broker holdings "
                "or calculate allocation; load portfolio-analysis for calculations.",
                EmptyArgs, self.financial_context, personal=True),
            "get_financial_profile": FinancialTool(
                "Retrieve dated profile, accounts, assets and liabilities.", EmptyArgs,
                self.profile, personal=True),
            "get_financial_goals": FinancialTool(
                "Retrieve independent goals and assumptions.", EmptyArgs,
                lambda _: self.record_subset("goals"), personal=True),
            "get_holding": FinancialTool(
                "Retrieve manual acquisition lots for a symbol.", QuoteArgs,
                self.holding, personal=True),
            "get_transaction_history": FinancialTool(
                "Retrieve a bounded transaction journal; not current holdings.", TransactionsArgs,
                self.transactions, personal=True),
            "calculate_portfolio": FinancialTool(
                "Fetch prices and calculate manual allocation, gains and net worth.", EmptyArgs,
                self.portfolio, personal=True, market=True),
            "calculate_retirement": FinancialTool(
                "Project future value, savings required and withdrawal balances.",
                calculations.RetirementArgs, calculations.retirement),
            "estimate_capital_gains": FinancialTool(
                "Illustrative US lot-specific capital gains using supplied tax rates.",
                calculations.TaxArgs,
                lambda args: calculations.tax_estimate(self.store.records(), args), personal=True),
            "calculate_performance": FinancialTool(
                "Price return, CAGR, annualized volatility and maximum drawdown.",
                calculations.PerformanceArgs, calculations.performance),
            "calculate_xirr": FinancialTool(
                "Money-weighted annual return from dated cash flows and terminal value.",
                calculations.XirrArgs, calculations.xirr),
            "calculate_allocation": FinancialTool(
                "Calculate differences from user-selected allocation targets, not orders.",
                calculations.AllocationArgs, calculations.allocation),
            "calculate_valuation": FinancialTool(
                "DCF with explicit assumptions and discount-rate sensitivity.",
                calculations.ValuationArgs, calculations.valuation),
            "get_historical_prices": FinancialTool(
                "Retrieve unadjusted prices, splits and dividends.", HistoryArgs,
                self.market.history, market=True),
            "get_company_fundamentals": FinancialTool(
                "Retrieve company/fund metrics; unknown metrics are null.", QuoteArgs,
                lambda args: self.market.fundamentals(args.symbol), market=True),
            "get_financial_statements": FinancialTool(
                "Retrieve up to four periods of financial statements.", StatementsArgs,
                self.market.statements, market=True),
            "search_company_news": FinancialTool(
                "Retrieve recent public-symbol news without private queries.", QuoteArgs,
                lambda args: self.market.news(args.symbol), market=True),
            "search_sec_filings": FinancialTool(
                "Retrieve official recent SEC filing references.", FilingsArgs,
                sec.filings, market=True),
            "get_sec_company_facts": FinancialTool(
                "Retrieve selected official SEC reported XBRL facts with units and period dates.",
                QuoteArgs, sec.facts, market=True),
            "get_economic_indicators": FinancialTool(
                "Retrieve dated FRED macroeconomic observations.", EconomicArgs, economics,
                market=True),
            "get_previous_recommendations": FinancialTool(
                "Retrieve dated decision journal; not fresh market evidence.", JournalArgs,
                lambda args: {"recommendations": self.store.journal("recommendation", args.limit)},
                personal=True),
        }

    def record_subset(self, field: str) -> dict:
        records = self.store.records()
        return {field: records.model_dump(mode="json")[field],
                "as_of": records.as_of.isoformat(), "provenance": records.provenance}

    def financial_context(self, _) -> dict:
        return self.store.records().model_dump(mode="json", exclude={"transactions"})

    def profile(self, _) -> dict:
        records = self.store.records()
        data = records.model_dump(mode="json")
        return {key: data[key] for key in
                ("profile", "accounts", "assets", "liabilities", "as_of", "provenance")}

    def holding(self, args: QuoteArgs) -> dict:
        records = self.store.records()
        lots = [lot.model_dump(mode="json") for lot in records.lots
                if lot.symbol.upper() == args.symbol.upper()]
        accounts = {lot["account_id"] for lot in lots}
        return {
            "lots": lots, "accounts": [item.model_dump(mode="json") for item in records.accounts
                                      if item.id in accounts],
            "as_of": records.as_of.isoformat(), "provenance": records.provenance,
        }

    def transactions(self, args: TransactionsArgs) -> dict:
        records = self.store.records()
        values = sorted(records.transactions, key=lambda item: item.date, reverse=True)
        if args.symbol:
            values = [item for item in values if item.symbol and
                      item.symbol.upper() == args.symbol.upper()]
        return {"transactions": [item.model_dump(mode="json") for item in values[:args.limit]],
                "as_of": records.as_of.isoformat(), "total_matching": len(values)}

    def portfolio(self, _, control: RunControl | None = None) -> dict:
        control = control or RunControl()
        started = time.monotonic()
        records = self.store.records()
        symbols = sorted({lot.symbol.upper() for lot in records.lots})
        quotes = {}
        for offset in range(0, len(symbols), 8):
            control.check()
            if time.monotonic() - started > 120:
                raise TimeoutError("Portfolio pricing exceeded its total execution budget.")
            quotes.update(ReadExecutor().execute([
                ReadOperation(symbol, partial(self.market.quote, symbol))
                for symbol in symbols[offset:offset + 8]
            ], control))
        result = calculations.portfolio(records, quotes)
        result["market_snapshots"] = quotes
        return result
