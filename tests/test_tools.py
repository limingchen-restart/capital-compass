from datetime import UTC, datetime

import pandas as pd

from capital_compass.integrations import tools


def test_latest_trading_close_is_usable_on_weekend(monkeypatch):
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 8, 4, 0, tzinfo=UTC)

    class Ticker:
        def __init__(self):
            self.history_metadata = {"currency": "USD", "instrumentType": "ETF"}

        def history(self, **kwargs):
            assert kwargs == {"period": "1mo", "auto_adjust": False, "raise_errors": True}
            return pd.DataFrame(
                {"Close": [100.0], "Volume": [500]},
                index=pd.to_datetime(["2026-11-06T00:00:00-05:00"]),
            )

    monkeypatch.setattr(tools, "datetime", FixedClock)
    monkeypatch.setattr(tools.yf, "Ticker", lambda symbol: Ticker())
    result = tools.quote("VTI")
    assert result["close"] == 100
    assert result["price_as_of"].startswith("2026-11-06")
    assert result["retrieved_at"].startswith("2026-11-08")
    assert "not an executable or real-time quote" in result["limitations"]
