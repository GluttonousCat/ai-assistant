"""The holder sync talks to the supplier while no database connection is held."""
import pandas as pd

from tools.market import sync_holders


def test_supplier_is_called_while_no_connection_is_held(monkeypatch):
    events = []

    class Client:
        def __init__(self, **options):
            self.options = options

        def __enter__(self):
            events.append(("open", self.options.get("read_only", False)))
            return self

        def __exit__(self, *exc):
            events.append("close")

        def fetch_one(self, sql, params):
            assert params == ("600000.SH",)
            return {"latest": None}

        def executemany(self, sql, rows):
            events.append(("write", [(row[0], row[1], row[2]) for row in rows]))

    class Supplier:
        def top10_holders(self, **kwargs):
            events.append("supplier")
            return pd.DataFrame([{
                "ann_date": None, "end_date": "2026-09-30", "holder_name": "某基金",
                "hold_amount": 1.0, "hold_ratio": 1.0, "hold_float_ratio": 1.0,
                "hold_change": 0.0, "holder_type": "基金",
            }])

    monkeypatch.setattr("storage.repositories.financial.PgClient", Client)
    monkeypatch.setattr(sync_holders, "ensure_stock_schema", lambda: events.append("schema"))
    monkeypatch.setattr("tushare.pro_api", lambda token: Supplier())
    monkeypatch.setattr(sync_holders.time, "sleep", lambda seconds: None)

    assert sync_holders.sync("600000.SH", "浦发银行") == {"saved": 1, "failed": 0}
    assert events == [
        "schema", ("open", True), "close",          # the increment start is read in a short transaction
        "supplier",                                  # nothing held during the supplier call
        ("open", False), ("write", [("600000.SH", None, "2026-09-30")]), "close",
    ]


def test_increment_starts_the_day_after_the_latest_stored_period(monkeypatch):
    from datetime import date

    monkeypatch.setattr("storage.repositories.financial.latest_holder_date",
                        lambda ts_code: date(2026, 9, 30))
    assert sync_holders._since("600000.SH", 5) == "20260930"
    monkeypatch.setattr("storage.repositories.financial.latest_holder_date", lambda ts_code: None)
    assert sync_holders._since("600000.SH", 5) == f"{date.today().year - 5}0101"
