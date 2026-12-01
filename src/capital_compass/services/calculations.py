"""Deterministic financial math; monetary inputs and outputs use Decimal."""

import math
from datetime import date
from decimal import Decimal, localcontext
from statistics import stdev
from typing import Annotated

from pydantic import Field, model_validator

from capital_compass.core.schemas import StrictModel
from capital_compass.data.finance import FinancialRecords, Money

D = Decimal


class RetirementArgs(StrictModel):
    initial: Money = Field(ge=0, allow_inf_nan=False)
    monthly_savings: Money = Field(ge=0, allow_inf_nan=False)
    years: int = Field(ge=1, le=80)
    annual_return: D = Field(gt=-1, le=1, allow_inf_nan=False)
    inflation: D = Field(ge=0, le=1, allow_inf_nan=False)
    annual_withdrawal: Money = Field(default=D(0), ge=0, allow_inf_nan=False)
    target: Money | None = Field(default=None, gt=0, allow_inf_nan=False)


def retirement(args: RetirementArgs) -> dict:
    with localcontext() as context:
        context.prec = 80
        return _retirement(args)


def _retirement(args: RetirementArgs) -> dict:
    monthly = (1 + args.annual_return) ** (D(1) / 12) - 1
    periods = args.years * 12
    growth = (1 + monthly) ** periods
    annuity = D(periods) if monthly == 0 else (growth - 1) / monthly
    ending = args.initial * growth + args.monthly_savings * annuity
    required = None if args.target is None else max(
        D(0), (args.target - args.initial * growth) / annuity
    )
    balance = ending
    withdrawals = []
    for year in range(1, 31):
        spending = args.annual_withdrawal * (1 + args.inflation) ** (year - 1)
        balance = max(D(0), balance * (1 + args.annual_return) - spending)
        withdrawals.append({"year": year, "balance": str(balance.quantize(D("0.01")))})
    return {
        "nominal_value": str(ending.quantize(D("0.01"))),
        "real_value": str((ending / (1 + args.inflation) ** args.years).quantize(D("0.01"))),
        "required_monthly_savings": None if required is None else str(
            required.quantize(D("0.01"))
        ),
        "withdrawal_projection": withdrawals,
        "assumptions": args.model_dump(mode="json"),
        "limitations": [
            "Constant assumed returns; not a forecast or probability of success.",
            "Month-end contributions; withdrawals begin after saving, annually in nominal money.",
            "No taxes, fees, pension or Social Security; no sequence-of-returns modeling.",
        ],
    }


def portfolio(records: FinancialRecords, quotes: dict[str, dict]) -> dict:
    with localcontext() as context:
        context.prec = 80
        return _portfolio(records, quotes)


def _portfolio(records: FinancialRecords, quotes: dict[str, dict]) -> dict:
    currency = records.profile.currency if records.profile else "USD"
    accounts = {item.id: item for item in records.accounts}
    values: dict[str, dict] = {}
    limitations = [
        "Manual open lots are authoritative; transactions are a separate journal, not applied twice.",
        "No ETF look-through or foreign-exchange conversion; snapshot balances may be stale.",
    ]
    for account in records.accounts:
        if account.currency != currency:
            raise ValueError("Portfolio contains multiple currencies; FX conversion is unavailable.")
    for lot in records.lots:
        symbol = lot.symbol.upper()
        quote = quotes.get(symbol)
        if quote is None or quote.get("currency") != accounts[lot.account_id].currency:
            raise ValueError(f"Missing price or matching quote currency for {symbol}.")
        price = D(str(quote["close"]))
        if not price.is_finite() or price <= 0:
            raise ValueError("Portfolio price must be finite and positive.")
        if quote.get("data_quality") == "stale":
            limitations.append(f"Stale historical close for {symbol}; verify price_as_of.")
        position = values.setdefault(symbol, {
            "symbol": symbol, "quantity": D(0), "market_value": D(0),
            "cost_basis": D(0), "price_as_of": quote["price_as_of"],
        })
        position["quantity"] += lot.quantity
        position["market_value"] += lot.quantity * price
        if lot.cost_per_share is None:
            position["cost_basis"] = None
        elif position["cost_basis"] is not None:
            position["cost_basis"] += lot.quantity * lot.cost_per_share
    cash = sum((account.cash for account in records.accounts), D(0))
    total = cash + sum((item["market_value"] for item in values.values()), D(0))
    positions = []
    for item in values.values():
        cost = item["cost_basis"]
        positions.append({
            **{key: str(value) if isinstance(value, D) else value for key, value in item.items()},
            "allocation": str(item["market_value"] / total if total else D(0)),
            "unrealized_gain": None if cost is None else str(item["market_value"] - cost),
        })
    if any(item["cost_basis"] is None for item in values.values()):
        limitations.append("Missing cost basis; gain and tax estimates require clarification.")
    other = sum((item.value for item in records.assets if item.currency == currency), D(0))
    debts = sum((item.balance for item in records.liabilities if item.currency == currency), D(0))
    if any(item.currency != currency for item in [*records.assets, *records.liabilities]):
        raise ValueError("Net worth contains multiple currencies; FX conversion is unavailable.")
    return {
        "portfolio_value": str(total), "currency": currency, "cash": str(cash),
        "cash_allocation": str(cash / total if total else D(0)),
        "net_worth": str(total + other - debts),
        "positions": positions, "as_of": records.as_of.isoformat(),
        "largest_position_weight": str(max(
            (D(item["allocation"]) for item in positions), default=D(0)
        )),
        "concentration_hhi": str(sum(
            (D(item["allocation"]) ** 2 for item in positions), D(0)
        ) + (cash / total if total else D(0)) ** 2),
        "limitations": limitations,
    }


class TaxArgs(StrictModel):
    lot_id: str = Field(min_length=1, max_length=100)
    quantity: Money = Field(gt=0, allow_inf_nan=False)
    price: Money = Field(gt=0, allow_inf_nan=False)
    sale_date: date
    short_term_rate: D = Field(ge=0, le=1, allow_inf_nan=False)
    long_term_rate: D = Field(ge=0, le=1, allow_inf_nan=False)
    jurisdiction: str = Field(min_length=1, max_length=100)


def tax_estimate(records: FinancialRecords, args: TaxArgs) -> dict:
    with localcontext() as context:
        context.prec = 80
        return _tax_estimate(records, args)


def _tax_estimate(records: FinancialRecords, args: TaxArgs) -> dict:
    lot = next((item for item in records.lots if item.id == args.lot_id), None)
    if lot is None:
        raise ValueError("Unknown acquisition lot.")
    if lot.cost_per_share is None:
        raise ValueError("Missing cost basis. Ask the user; do not invent it.")
    if args.quantity > lot.quantity or args.sale_date < lot.acquisition_date:
        raise ValueError("Sale quantity or date is inconsistent with the lot.")
    account = next(item for item in records.accounts if item.id == lot.account_id)
    if args.jurisdiction.upper() != "US":
        raise ValueError("Only illustrative US capital-gains estimates are supported.")
    if records.profile and records.profile.jurisdiction not in {None, "US", "us"}:
        raise ValueError("Estimate jurisdiction conflicts with the financial profile.")
    try:
        anniversary = lot.acquisition_date.replace(year=lot.acquisition_date.year + 1)
    except ValueError:
        anniversary = date(lot.acquisition_date.year + 1, 2, 28)
    long_term = args.sale_date > anniversary
    gain = args.quantity * (args.price - lot.cost_per_share)
    taxable = account.type == "taxable"
    return {
        "gain": str(gain), "long_term": long_term, "account_type": account.type,
        "estimated_tax": str(max(D(0), gain) * (
            args.long_term_rate if long_term else args.short_term_rate
        )) if taxable else None,
        "assumptions": args.model_dump(mode="json"),
        "limitations": [
            "User-supplied tax rates; excludes state tax, NIIT, wash sales and loss offsets.",
            "Non-taxable accounts need account-specific distribution rules; no tax estimate.",
            "Decision support, not tax advice or a trade.",
        ],
    }


class PerformanceArgs(StrictModel):
    prices: list[Annotated[float, Field(ge=1e-8, le=1e18)]] = Field(
        min_length=2, max_length=5000
    )
    periods_per_year: int = Field(default=252, ge=1, le=366)

    @model_validator(mode="after")
    def valid_prices(self):
        if any(not math.isfinite(value) or value <= 0 for value in self.prices):
            raise ValueError("Prices must be finite and positive.")
        return self


def performance(args: PerformanceArgs) -> dict:
    returns = [b / a - 1 for a, b in zip(args.prices, args.prices[1:])]
    peak = args.prices[0]
    drawdown = 0.0
    for price in args.prices:
        peak = max(peak, price)
        drawdown = min(drawdown, price / peak - 1)
    exponent = math.log(args.prices[-1] / args.prices[0]) * (
        args.periods_per_year / (len(args.prices) - 1)
    )
    if exponent > 709:
        raise ValueError("Annualized return exceeds numerical limits; verify prices and frequency.")
    return {
        "price_return": args.prices[-1] / args.prices[0] - 1,
        "cagr": math.expm1(exponent),
        "annualized_volatility": stdev(returns) * math.sqrt(args.periods_per_year)
        if len(returns) > 1 else None,
        "maximum_drawdown": drawdown,
        "limitations": ["Equally spaced price series only; excludes dividends and cash flows."],
    }


class CashFlow(StrictModel):
    date: date
    amount: Money = Field(allow_inf_nan=False)


class XirrArgs(StrictModel):
    cash_flows: list[CashFlow] = Field(min_length=2, max_length=10000)


def xirr(args: XirrArgs) -> dict:
    flows = sorted(args.cash_flows, key=lambda item: item.date)
    if not any(item.amount < 0 for item in flows) or not any(item.amount > 0 for item in flows):
        raise ValueError("XIRR requires positive and negative cash flows, including ending value.")
    if flows[0].date == flows[-1].date:
        raise ValueError("XIRR requires cash flows on different dates.")
    if (flows[-1].date - flows[0].date).days > 36525:
        raise ValueError("XIRR cash flows must span at most 100 years.")
    def npv(rate):
        return sum(item.amount / (1 + D(str(rate))) ** (
            D((item.date - flows[0].date).days) / 365
        ) for item in flows)
    low, high = -0.999, 100.0
    if npv(low) * npv(high) >= 0:
        raise ValueError("No bracketed XIRR root between -99.9% and 10000%.")
    for _ in range(200):
        mid = (low + high) / 2
        if npv(low) * npv(mid) <= 0:
            high = mid
        else:
            low = mid
    return {"xirr": (low + high) / 2,
            "limitations": ["Actual/365; cash-flow sign changes can produce multiple roots."]}


class ValuationArgs(StrictModel):
    annual_cash_flow: Money = Field(gt=0, allow_inf_nan=False)
    growth_rates: list[D] = Field(min_length=1, max_length=20)
    discount_rate: D = Field(ge=D("0.000001"), le=1, allow_inf_nan=False)
    terminal_growth: D = Field(ge=0, lt=1, allow_inf_nan=False)
    shares: Money = Field(gt=0, allow_inf_nan=False)
    net_debt: Money = Field(allow_inf_nan=False)

    @model_validator(mode="after")
    def valid_rates(self):
        if self.discount_rate - self.terminal_growth < D("0.000001"):
            raise ValueError("Discount rate must exceed terminal growth by at least 0.000001.")
        if any(not value.is_finite() or not -1 < value <= 1 for value in self.growth_rates):
            raise ValueError("Growth rates must be finite and between -1 and 1.")
        return self


def valuation(args: ValuationArgs) -> dict:
    scenarios = []
    for shift in (D("-0.01"), D(0), D("0.01")):
        rate = args.discount_rate + shift
        if rate <= args.terminal_growth:
            continue
        cash, pv = args.annual_cash_flow, D(0)
        for year, growth in enumerate(args.growth_rates, 1):
            cash *= 1 + growth
            pv += cash / (1 + rate) ** year
        pv += cash * (1 + args.terminal_growth) / (
            rate - args.terminal_growth
        ) / (1 + rate) ** len(args.growth_rates)
        scenarios.append({"discount_rate": str(rate),
                          "value_per_share": str((pv - args.net_debt) / args.shares)})
    return {"scenarios": scenarios, "assumptions": args.model_dump(mode="json"),
            "limitations": ["DCF sensitivity, not a verified fair value or price target."]}


class AllocationArgs(StrictModel):
    values: dict[str, Money]
    targets: dict[str, D]

    @model_validator(mode="after")
    def valid_allocation(self):
        if not self.values or set(self.values) != set(self.targets):
            raise ValueError("Current values and targets must have the same nonempty symbols.")
        if any(not v.is_finite() or v < 0 for v in self.values.values()):
            raise ValueError("Values must be finite and nonnegative.")
        if any(not v.is_finite() or not 0 <= v <= 1 for v in self.targets.values()):
            raise ValueError("Target weights must be between zero and one.")
        if sum(self.targets.values()) != 1:
            raise ValueError("Target weights must sum exactly to one.")
        return self


def allocation(args: AllocationArgs) -> dict:
    total = sum(args.values.values())
    return {"total": str(total), "changes": {
        symbol: str(total * args.targets[symbol] - value)
        for symbol, value in args.values.items()
    }, "limitations": ["User-selected targets; excludes fees, taxes and execution constraints."]}
