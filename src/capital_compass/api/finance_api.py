from fastapi import Depends, FastAPI, HTTPException

from capital_compass.core.schemas import EmptyArgs
from capital_compass.data.finance import (
    CSVImport,
    DecisionOutcome,
    FinanceStore,
    FinancialRecords,
    MonitorSettings,
    RecordsUpdate,
)
from capital_compass.integrations.market import YahooProvider
from capital_compass.services.financial_tools import FinancialTools
from capital_compass.services.monitoring import Monitor


def register_finance(app: FastAPI, store: FinanceStore, monitor: Monitor,
                     authorize, configuration, research_lock):
    dependencies = [Depends(authorize)]

    @app.get("/api/finance/schema", dependencies=dependencies)
    def schema():
        return FinancialRecords.model_json_schema()

    @app.get("/api/finance/records", dependencies=dependencies)
    def records():
        return store.get("records") or {"data": None, "revision": 0, "updated_at": None}

    @app.put("/api/finance/records", dependencies=dependencies)
    def update_records(body: RecordsUpdate):
        if not research_lock.acquire(blocking=False):
            raise HTTPException(409, "Wait for the active analysis before changing financial records.")
        try:
            return store.save_records(body)
        finally:
            research_lock.release()

    @app.post("/api/finance/import/lots", dependencies=dependencies)
    def import_lots(body: CSVImport):
        if not research_lock.acquire(blocking=False):
            raise HTTPException(409, "Wait for the active analysis before importing lots.")
        try:
            return store.import_lots(body)
        finally:
            research_lock.release()

    @app.get("/api/finance/portfolio", dependencies=dependencies)
    def portfolio():
        return FinancialTools(store, configuration.snapshot(), YahooProvider()).portfolio(EmptyArgs())

    @app.get("/api/finance/journal", dependencies=dependencies)
    def journal():
        return {"recommendations": store.journal("recommendation"),
                "clarifications": store.journal("clarification"),
                "monitoring": store.journal("monitor"),
                "outcomes": store.journal("outcome")}

    @app.post("/api/finance/journal/outcomes", dependencies=dependencies)
    def save_outcome(body: DecisionOutcome):
        store.save_outcome(body)
        return {"saved": True}

    @app.get("/api/finance/monitor", dependencies=dependencies)
    def monitor_settings():
        return monitor.settings().model_dump(mode="json")

    @app.put("/api/finance/monitor", dependencies=dependencies)
    def save_monitor(body: MonitorSettings):
        return store.put("monitor_settings", body.model_dump(mode="json"))

    @app.post("/api/finance/monitor/run", dependencies=dependencies)
    def run_monitor():
        return monitor.run()
