"""Validated manual financial records, separate from conversation memory."""

import csv
import io
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field, model_validator

from capital_compass.core.schemas import QuoteArgs, StrictModel
from capital_compass.data.history import History

Money = Annotated[Decimal, Field(max_digits=24, decimal_places=8)]


class Profile(StrictModel):
    currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")
    age: int | None = Field(default=None, ge=0, le=120)
    jurisdiction: str | None = Field(default=None, max_length=100)
    filing_status: str | None = Field(default=None, max_length=100)
    monthly_income: Money | None = Field(default=None, ge=0, allow_inf_nan=False)
    monthly_expenses: Money | None = Field(default=None, ge=0, allow_inf_nan=False)
    risk_tolerance: Literal["low", "medium", "high"] | None = None
    effective_date: date


class Account(StrictModel):
    id: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=200)
    type: Literal["taxable", "retirement", "bank", "other"]
    currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")
    cash: Money = Field(default=Decimal(0), ge=0, allow_inf_nan=False)
    effective_date: date


class Lot(QuoteArgs):
    id: str = Field(min_length=1, max_length=100)
    account_id: str = Field(min_length=1, max_length=100)
    acquisition_date: date
    quantity: Money = Field(gt=0, allow_inf_nan=False)
    cost_per_share: Money | None = Field(default=None, ge=0, allow_inf_nan=False)


class Asset(StrictModel):
    id: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=200)
    type: Literal["real_estate", "cash", "private_investment", "other"]
    value: Money = Field(ge=0, allow_inf_nan=False)
    currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")
    effective_date: date


class Liability(StrictModel):
    id: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=200)
    balance: Money = Field(ge=0, allow_inf_nan=False)
    annual_rate: Money | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    monthly_payment: Money | None = Field(default=None, ge=0, allow_inf_nan=False)
    currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")
    effective_date: date


class Goal(StrictModel):
    id: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=200)
    target_amount: Money = Field(gt=0, allow_inf_nan=False)
    target_date: date
    priority: Literal["high", "medium", "low"] = "medium"
    annual_return: Money = Field(ge=-Decimal("0.99"), le=1, allow_inf_nan=False)
    inflation: Money = Field(ge=0, le=1, allow_inf_nan=False)
    effective_date: date

    @model_validator(mode="after")
    def dates(self):
        if self.target_date <= self.effective_date:
            raise ValueError("Goal target date must follow its effective date.")
        return self


class Transaction(StrictModel):
    id: str = Field(min_length=1, max_length=100)
    account_id: str = Field(min_length=1, max_length=100)
    date: date
    type: Literal["buy", "sell", "dividend", "split", "deposit", "withdrawal", "fee", "transfer"]
    symbol: str | None = Field(default=None, pattern=r"^[A-Za-z0-9^][A-Za-z0-9.^=-]{0,19}$")
    quantity: Money | None = Field(default=None, gt=0, allow_inf_nan=False)
    amount: Money = Field(ge=0, allow_inf_nan=False)
    notes: str = Field(default="", max_length=1000)

    @model_validator(mode="after")
    def trade_fields(self):
        if self.type in {"buy", "sell", "split"} and (
            self.symbol is None or self.quantity is None
        ):
            raise ValueError("Buys, sells and splits require symbol and quantity.")
        return self


class FinancialRecords(StrictModel):
    profile: Profile | None = None
    accounts: list[Account] = Field(default_factory=list, max_length=100)
    assets: list[Asset] = Field(default_factory=list, max_length=1000)
    liabilities: list[Liability] = Field(default_factory=list, max_length=1000)
    lots: list[Lot] = Field(default_factory=list, max_length=5000)
    transactions: list[Transaction] = Field(default_factory=list, max_length=10000)
    goals: list[Goal] = Field(default_factory=list, max_length=100)
    as_of: date
    provenance: Literal["manual", "csv"] = "manual"

    @model_validator(mode="after")
    def integrity(self):
        for field in ("accounts", "assets", "liabilities", "lots", "transactions", "goals"):
            values = getattr(self, field)
            if len({record.id for record in values}) != len(values):
                raise ValueError(f"Duplicate IDs in {field}.")
        accounts = {account.id: account for account in self.accounts}
        for record in [*self.lots, *self.transactions]:
            if record.account_id not in accounts:
                raise ValueError("Lot or transaction references an unknown account.")
        for lot in self.lots:
            if lot.acquisition_date > self.as_of:
                raise ValueError("Lot acquisition date exceeds the holdings snapshot date.")
        dates = [item.effective_date for item in [
            *self.accounts, *self.assets, *self.liabilities, *self.goals,
        ]]
        if self.profile:
            dates.append(self.profile.effective_date)
        if self.as_of > date.today() or any(value > self.as_of for value in dates):
            raise ValueError("Effective dates must not exceed the non-future snapshot date.")
        if any(item.date > self.as_of for item in self.transactions):
            raise ValueError("Transaction date exceeds the snapshot date.")
        return self


class RecordsUpdate(StrictModel):
    records: FinancialRecords
    revision: int = Field(ge=0)
    confirmed: Literal[True]


class CSVImport(StrictModel):
    csv: str = Field(min_length=1, max_length=1_000_000)
    revision: int = Field(ge=0)
    as_of: date
    confirmed: Literal[True]


class Watch(QuoteArgs):
    above: Money | None = Field(default=None, gt=0, allow_inf_nan=False)
    below: Money | None = Field(default=None, gt=0, allow_inf_nan=False)
    earnings: bool = True
    change_percent: Money | None = Field(default=None, ge=1, le=100, allow_inf_nan=False)
    news: bool = False

    @model_validator(mode="after")
    def thresholds(self):
        if self.above is not None and self.below is not None and self.below >= self.above:
            raise ValueError("Below threshold must be less than above threshold.")
        self.symbol = self.symbol.upper()
        return self


class MonitorSettings(StrictModel):
    enabled: bool = False
    interval_minutes: int = Field(default=1440, ge=15, le=10080)
    portfolio_review: bool = False
    watchlist: list[Watch] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def unique_symbols(self):
        if len({item.symbol for item in self.watchlist}) != len(self.watchlist):
            raise ValueError("Duplicate watchlist symbols.")
        return self


class DecisionOutcome(StrictModel):
    recommendation_id: str = Field(min_length=1, max_length=100)
    observed_at: date
    outcome: str = Field(min_length=1, max_length=4000)

    @model_validator(mode="after")
    def non_future(self):
        if self.observed_at > date.today():
            raise ValueError("An observed outcome cannot be future-dated.")
        return self


class FinanceStore:
    def __init__(self, history: History):
        self.history = history

    def _initialize(self, db):
        db.execute("""CREATE TABLE IF NOT EXISTS financial_documents (
            key TEXT PRIMARY KEY, payload TEXT NOT NULL, revision INTEGER NOT NULL,
            updated_at TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS financial_journal (
            id TEXT PRIMARY KEY, kind TEXT NOT NULL, created_at TEXT NOT NULL,
            payload TEXT NOT NULL)""")

    def get(self, key: str) -> dict | None:
        with self.history._db() as db:
            self._initialize(db)
            row = db.execute(
                "SELECT * FROM financial_documents WHERE key=?", (key,)
            ).fetchone()
            if row is None:
                return None
            return {
                "data": json.loads(self.history.decode(row["payload"], f"finance:{key}")),
                "revision": row["revision"],
                "updated_at": row["updated_at"],
            }

    def put(self, key: str, data: dict, revision: int | None = None) -> dict:
        with self.history._db() as db:
            self._initialize(db)
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT revision FROM financial_documents WHERE key=?", (key,)
            ).fetchone()
            current = row["revision"] if row else 0
            if revision is not None and revision != current:
                raise ValueError("Financial records changed. Reload before saving.")
            now = datetime.now(UTC).isoformat()
            payload = self.history.encode(json.dumps(data), f"finance:{key}")
            db.execute(
                "INSERT INTO financial_documents VALUES(?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET payload=excluded.payload, "
                "revision=excluded.revision, updated_at=excluded.updated_at",
                (key, payload, current + 1, now),
            )
        return {"data": data, "revision": current + 1, "updated_at": now}

    def records(self) -> FinancialRecords:
        saved = self.get("records")
        if saved is None:
            raise ValueError("No manual financial records. Add and confirm a dated snapshot.")
        return FinancialRecords.model_validate(saved["data"])

    def save_records(self, update: RecordsUpdate) -> dict:
        return self.put("records", update.records.model_dump(mode="json"), update.revision)

    def import_lots(self, body: CSVImport) -> dict:
        saved = self.get("records")
        if saved is None:
            raise ValueError("Create accounts and a financial snapshot before importing lots.")
        records = FinancialRecords.model_validate(saved["data"])
        reader = csv.DictReader(io.StringIO(body.csv))
        fields = {"id", "account_id", "symbol", "acquisition_date", "quantity", "cost_per_share"}
        if reader.fieldnames is None or set(reader.fieldnames) != fields:
            raise ValueError("CSV headers must be: " + ",".join(sorted(fields)))
        lots = []
        for row in reader:
            if len(lots) >= 5000:
                raise ValueError("CSV exceeds 5000 lots.")
            lots.append(Lot.model_validate({
                **row, "cost_per_share": row["cost_per_share"] or None,
            }))
        if not lots:
            raise ValueError("CSV contains no lots.")
        data = records.model_dump(mode="json")
        data.update(lots=[lot.model_dump(mode="json") for lot in lots],
                    as_of=body.as_of.isoformat(), provenance="csv")
        return self.save_records(RecordsUpdate(
            records=FinancialRecords.model_validate(data),
            revision=body.revision, confirmed=True,
        ))

    def append(self, kind: str, data: dict, *, record_id: str | None = None):
        record_id = record_id or str(uuid4())
        with self.history._db() as db:
            self._initialize(db)
            db.execute(
                "INSERT INTO financial_journal VALUES(?,?,?,?) ON CONFLICT(id) DO NOTHING",
                (record_id, kind, datetime.now(UTC).isoformat(),
                 self.history.encode(json.dumps(data), f"finance-journal:{record_id}")),
            )

    def journal(self, kind: str, limit: int = 20) -> list[dict]:
        with self.history._db() as db:
            self._initialize(db)
            return [
                {"id": row["id"], "created_at": row["created_at"],
                 "data": json.loads(self.history.decode(
                     row["payload"], f"finance-journal:{row['id']}"
                 ))}
                for row in db.execute(
                    "SELECT * FROM financial_journal WHERE kind=? "
                    "ORDER BY created_at DESC, rowid DESC LIMIT ?", (kind, limit)
                )
            ]

    def save_outcome(self, outcome: DecisionOutcome):
        with self.history._db() as db:
            self._initialize(db)
            row = db.execute(
                "SELECT id FROM financial_journal WHERE id=? AND kind='recommendation'",
                (outcome.recommendation_id,),
            ).fetchone()
            if row is None:
                raise ValueError("Unknown recommendation ID.")
        self.append("outcome", outcome.model_dump(mode="json"))
