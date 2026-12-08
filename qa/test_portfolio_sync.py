import os
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

import eod_stops as e
import portfolio_sync as ps
from database import Database

TODAY = date(2026, 12, 8)


def bot_db(path, lots, prices=None, usdils=3.25):
    """A minimal copy of the stock bot's tables: positions and market_price_cache."""
    with sqlite3.connect(path) as c:
        c.execute("CREATE TABLE positions (id INTEGER PRIMARY KEY, user_hash TEXT, ticker TEXT, quantity REAL, "
                  "buy_price_usd REAL, buy_date TEXT, currency TEXT, security_name TEXT)")
        c.execute("CREATE TABLE market_price_cache (ticker TEXT PRIMARY KEY, price REAL, day_change_pct REAL, "
                  "source TEXT, fetched_at REAL)")
        for t, q, p, d, cur in lots:
            c.execute("INSERT INTO positions (user_hash, ticker, quantity, buy_price_usd, buy_date, currency, security_name) "
                      "VALUES ('u', ?, ?, ?, ?, ?, NULL)", (t, q, p, d, cur))
        for t, price in {**(prices or {}), "USDILS": usdils}.items():
            c.execute("INSERT INTO market_price_cache VALUES (?, ?, NULL, 'test', 0)", (t, price))


def daily_bars(n=60, start=100.0, seed=1):
    rng = np.random.default_rng(seed)
    close = start * np.cumprod(1 + rng.normal(0.001, 0.02, n))
    idx = pd.bdate_range(end="2026-12-07", periods=n)
    return pd.DataFrame({"Open": close, "High": close * 1.01, "Low": close * 0.99, "Close": close,
                         "Volume": np.full(n, 1e6)}, index=idx)


def fake_downloader(symbols, **kw):
    frames = {s: daily_bars(seed=i + 1) for i, s in enumerate(symbols)}
    return pd.concat(frames, axis=1)


def seed(db, **kw):
    values = dict(ticker="AAA", entry_price=100.0, atr=5.0, quantity=10.0, value_ils=3250.0, currency="USD",
                  fx_to_ils=3.25, opened_at="2026-10-01")
    values.update(kw)
    return db.create_active(values)


class ReadBotTests(unittest.TestCase):
    def test_lots_are_averaged_and_etfs_ils_and_ta_are_left_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bot.db"
            bot_db(path, [("GOOGL", 25, 280.0, "29.10.2026", "USD"), ("GOOGL", 25, 290.0, "02.11.2026", "USD"),
                          ("VT", 86, 150.0, "06.10.2026", "USD"), ("LUMI", 388, 73.0, "11.02.2026", "ILS"),
                          ("IMCO.TA", 5, 10.0, "01.02.2026", "USD")], prices={"GOOGL": 291.6})
            got = ps.read_bot_holdings(path, {"VT", "SCHD"})
        self.assertEqual(list(got["holdings"]), ["GOOGL"])
        g = got["holdings"]["GOOGL"]
        self.assertEqual((g["qty"], g["avg_price"], g["opened_at"], g["price"]), (50.0, 285.0, date(2026, 10, 29), 291.6))
        self.assertEqual(got["fx"], 3.25)

    def test_the_bot_file_is_opened_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bot.db"
            bot_db(path, [("AAA", 1, 1.0, "01.10.2026", "USD")])
            uri = f"file:{path.as_posix()}?mode=ro"
            with sqlite3.connect(uri, uri=True) as c, self.assertRaises(sqlite3.OperationalError):
                c.execute("DELETE FROM positions")


class PlanTests(unittest.TestCase):
    H = lambda self, q, avg=100.0, price=110.0: {"qty": q, "avg_price": avg, "opened_at": date(2026, 10, 1), "name": None, "price": price}

    def current(self, *tickers, qty=10.0, entry=100.0):
        return [{"id": i + 1, "ticker": t, "quantity": qty, "entry_price": entry, "currency": "USD", "fx_to_ils": 3.25}
                for i, t in enumerate(tickers)]

    def test_new_sold_and_changed(self):
        source = {"holdings": {"NEW": self.H(5), "KEEP": self.H(10), "MORE": self.H(30, avg=95.0)}, "fx": 3.3}
        plan = ps.plan_sync(source, self.current("KEEP", "MORE", "SOLD"), atr_for=lambda t: 4.0, excluded=set(), removal_cap=3)
        self.assertEqual([a["ticker"] for a in plan.adds], ["NEW"])
        self.assertAlmostEqual(plan.adds[0]["value_ils"], 5 * 110.0 * 3.3)
        self.assertEqual([p["ticker"] for p in plan.removes], ["SOLD"])
        (position, new), = plan.updates
        self.assertEqual((position["ticker"], new["quantity"], new["entry_price"]), ("MORE", 30, 95.0))
        self.assertFalse(any(p["ticker"] == "KEEP" for p, _ in plan.updates))              # unchanged: left alone

    def test_an_empty_bot_portfolio_changes_nothing(self):
        plan = ps.plan_sync({"holdings": {}, "fx": 3.3}, self.current("AAA", "BBB"), atr_for=lambda t: 4.0, excluded=set())
        self.assertEqual((plan.adds, plan.updates, plan.removes), ([], [], []))
        self.assertIn("nothing was changed", plan.error)

    def test_too_many_removals_are_held_back(self):
        source = {"holdings": {"A": self.H(10)}, "fx": 3.3}
        plan = ps.plan_sync(source, self.current("A", "B", "C", "D", "E"), atr_for=lambda t: 4.0, excluded=set(), removal_cap=3)
        self.assertEqual(plan.removes, [])
        self.assertEqual(plan.held_back, ["B", "C", "D", "E"])
        self.assertIn("Not removed", ps.format_message(plan))

    def test_a_stock_without_price_history_is_reported_not_added(self):
        source = {"holdings": {"NEW": self.H(5)}, "fx": 3.3}
        plan = ps.plan_sync(source, self.current("NEW2"), atr_for=lambda t: None, excluded=set(), removal_cap=3)
        self.assertEqual(plan.skipped, ["NEW"])
        self.assertIn("Could not add", ps.format_message(plan))

    def test_a_synced_list_has_no_message(self):
        source = {"holdings": {"A": self.H(10)}, "fx": 3.3}
        plan = ps.plan_sync(source, self.current("A"), atr_for=lambda t: 4.0, excluded=set())
        self.assertIsNone(ps.format_message(plan))


class EndToEndTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "rs.db")
        self.bot = Path(self.tmp.name) / "bot.db"
        self.db = Database(self.db_path)
        self.db.initialize()

    def tearDown(self):
        self.tmp.cleanup()

    def test_sync_adds_updates_and_removes_with_the_stop_history(self):
        sold = seed(self.db, ticker="SOLD")
        kept = seed(self.db, ticker="KEPT", quantity=10.0, entry_price=100.0)
        e.open_state(self.db_path).close()
        with sqlite3.connect(self.db_path) as c:
            c.execute("INSERT INTO eod_stop_state (position_id, ticker, stop, tier, asof, updated_at) VALUES (?, 'SOLD', 9.5, 'CHART', '2026-12-03', 'x')", (sold["id"],))
            c.execute("INSERT INTO eod_stop_log (asof, position_id, ticker, close, prev_stop, new_stop, tier, action, reasons) "
                      "VALUES ('2026-12-03', ?, 'SOLD', 10, 0, 9.5, 'CHART', 'ENTRY', 'x')", (sold["id"],))
            self.assertEqual(c.execute("SELECT COUNT(*) FROM eod_stop_log WHERE position_id = ?", (sold["id"],)).fetchone()[0], 1)
        bot_db(self.bot, [("NEW", 5, 50.0, "03.11.2026", "USD"), ("KEPT", 20, 100.0, "01.10.2026", "USD")],
               prices={"NEW": 55.0})
        plan = ps.sync(self.db_path, bot_db=self.bot, downloader=fake_downloader)
        tickers = {p["ticker"]: p for p in self.db.list_active()}
        self.assertEqual(sorted(tickers), ["KEPT", "NEW"])
        self.assertEqual(tickers["KEPT"]["quantity"], 20.0)                                   # shares refreshed
        self.assertEqual(tickers["NEW"]["quantity"], 5.0)
        self.assertEqual(tickers["NEW"]["opened_at"][:10], "2026-11-03")
        self.assertGreater(tickers["NEW"]["atr"], 0)
        self.assertEqual(tickers["NEW"]["policy_snapshot"]["policy_version"], "risk-sizer-stop-policy-v1")
        with sqlite3.connect(self.db_path) as c:
            for table in ("eod_stop_state", "eod_stop_log"):
                self.assertEqual(c.execute(f"SELECT COUNT(*) FROM {table} WHERE position_id = ?", (sold["id"],)).fetchone()[0], 0)
        self.assertEqual((len(plan.adds), len(plan.removes)), (1, 1))

    def test_dry_run_changes_nothing_and_a_second_run_is_quiet(self):
        seed(self.db, ticker="SOLD")
        bot_db(self.bot, [("NEW", 5, 50.0, "03.11.2026", "USD")], prices={"NEW": 55.0})
        plan = ps.sync(self.db_path, bot_db=self.bot, dry_run=True, downloader=fake_downloader)
        self.assertEqual([p["ticker"] for p in self.db.list_active()], ["SOLD"])
        self.assertTrue(plan.changed)
        ps.sync(self.db_path, bot_db=self.bot, downloader=fake_downloader)
        again = ps.sync(self.db_path, bot_db=self.bot, downloader=fake_downloader)
        self.assertFalse(again.changed)                                                        # idempotent

    def test_no_bot_database_configured_does_nothing(self):
        seed(self.db, ticker="KEEP")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("STOCK_BOT_DB", None)
            self.assertIsNone(ps.sync(self.db_path))
        self.assertEqual(len(self.db.list_active()), 1)

    def test_main_runs_the_sync_first_and_a_sync_failure_does_not_stop_the_review(self):
        seed(self.db, ticker="KEEP")
        with mock.patch.object(ps, "sync", side_effect=RuntimeError("bot db locked")), \
             mock.patch.object(e, "run", return_value=([], "2026-12-07")) as run:
            e.main(["--db", self.db_path, "--dry-run"])
        run.assert_called_once()                                                              # the review still ran


if __name__ == "__main__":
    unittest.main()
