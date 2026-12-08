"""Keep the Risk Sizer positions in step with the Telegram portfolio bot (stock-bot).

The stock bot knows what you really hold (its lots come from your Leumi ledger import and from Add Buy / Record
Sell).  Risk Sizer only needs the list of US stocks, their share counts and entry prices, so the EOD job copies that
list at the start of every run:

  * a stock the bot holds and Risk Sizer does not   -> added (its chart stop is created by tonight's review),
  * a stock Risk Sizer has and the bot no longer has -> removed, with its stop record, history and holds,
  * a stock in both                                  -> shares, entry price (average of the lots) and value refreshed.

The bot's SQLite file is opened read-only.  ETFs are never copied (SYNC_EXCLUDED_TICKERS, default VT,SCHD,QTUM),
Israeli lots (currency ILS) are ignored, and two guards stop a bad import from wiping the list: an empty bot
portfolio changes nothing, and more than SYNC_MAX_REMOVALS removals in one run are held back and reported.

    python eod_stops.py --sync-only --dry-run     # show what would change
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Mapping

DEFAULT_EXCLUDED = "VT,SCHD,QTUM"
DEFAULT_MAX_REMOVALS = 3
QTY_TOLERANCE = 0.01          # shares
ENTRY_TOLERANCE = 0.005       # 0.5 % of the entry price


def excluded_tickers() -> set[str]:
    raw = os.environ.get("SYNC_EXCLUDED_TICKERS", DEFAULT_EXCLUDED)
    return {t.strip().upper() for t in raw.split(",") if t.strip()}


def max_removals() -> int:
    try:
        return max(0, int(os.environ.get("SYNC_MAX_REMOVALS", DEFAULT_MAX_REMOVALS)))
    except ValueError:
        return DEFAULT_MAX_REMOVALS


def _parse_date(raw: str | None) -> date | None:
    for fmt in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw or "", fmt).date()
        except ValueError:
            pass
    return None


def read_bot_holdings(bot_db: str | Path, excluded: set[str] | None = None) -> dict[str, Any]:
    """{"holdings": {ticker: {qty, avg_price, opened_at, name, price}}, "fx": USD/ILS or None}.
    Read-only; US/foreign lots only; quantity-weighted average of the buy prices."""
    excluded = excluded_tickers() if excluded is None else excluded
    uri = f"file:{Path(bot_db).as_posix()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=10)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT ticker, quantity, buy_price_usd, buy_date, security_name FROM positions "
            "WHERE COALESCE(currency, 'USD') != 'ILS' AND quantity > 0").fetchall()
        prices = {r["ticker"].upper(): float(r["price"]) for r in
                  conn.execute("SELECT ticker, price FROM market_price_cache WHERE price > 0").fetchall()}
    holdings: dict[str, dict[str, Any]] = {}
    for r in rows:
        ticker = (r["ticker"] or "").strip().upper()
        if not ticker or ticker in excluded or ticker.endswith(".TA"):
            continue
        h = holdings.setdefault(ticker, {"qty": 0.0, "cost": 0.0, "opened_at": None, "name": None})
        h["qty"] += float(r["quantity"])
        h["cost"] += float(r["quantity"]) * float(r["buy_price_usd"])
        d = _parse_date(r["buy_date"])
        if d and (h["opened_at"] is None or d < h["opened_at"]):
            h["opened_at"] = d
        h["name"] = h["name"] or (r["security_name"] or None)
    out = {t: {"qty": h["qty"], "avg_price": h["cost"] / h["qty"], "opened_at": h["opened_at"] or date.today(),
               "name": h["name"], "price": prices.get(t)} for t, h in holdings.items() if h["qty"] > 0}
    return {"holdings": out, "fx": prices.get("USDILS")}


@dataclass
class Plan:
    adds: list[dict[str, Any]] = field(default_factory=list)
    updates: list[tuple[dict[str, Any], dict[str, Any]]] = field(default_factory=list)   # (position, new values)
    removes: list[dict[str, Any]] = field(default_factory=list)
    held_back: list[str] = field(default_factory=list)        # removals refused by the safety cap
    skipped: list[str] = field(default_factory=list)          # additions that could not be priced
    error: str | None = None

    @property
    def changed(self) -> bool:
        return bool(self.adds or self.updates or self.removes or self.held_back or self.skipped or self.error)


def plan_sync(source: Mapping[str, Any], current: list[dict[str, Any]], *, atr_for: Callable[[str], float | None],
              fallback_fx: float | None = None, excluded: set[str] | None = None,
              removal_cap: int | None = None) -> Plan:
    """Pure: compare the bot's holdings with Risk Sizer's active positions.
    `atr_for(ticker)` gives the 14-day ATR for a new position (None = no price history)."""
    excluded = excluded_tickers() if excluded is None else excluded
    removal_cap = max_removals() if removal_cap is None else removal_cap
    holdings = source["holdings"]
    plan = Plan()
    if not holdings:
        plan.error = "the portfolio bot reports no US holdings, so nothing was changed"
        return plan
    mine = {p["ticker"].upper(): p for p in current if not p["ticker"].upper().endswith(".TA")}
    fx = source.get("fx") or fallback_fx
    for ticker, h in sorted(holdings.items()):
        price = h["price"] or h["avg_price"]
        position = mine.get(ticker)
        if position is None:
            atr = atr_for(ticker)
            if not atr or atr <= 0 or not fx:
                plan.skipped.append(ticker)
                continue
            plan.adds.append({"ticker": ticker, "entry_price": h["avg_price"], "atr": float(atr), "quantity": h["qty"],
                              "value_ils": h["qty"] * price * fx, "currency": "USD", "fx_to_ils": fx,
                              "display_name": h["name"], "opened_at": h["opened_at"].isoformat()})
            continue
        new: dict[str, Any] = {}
        if abs(position["quantity"] - h["qty"]) > QTY_TOLERANCE:
            new["quantity"] = h["qty"]
        if abs(position["entry_price"] - h["avg_price"]) > ENTRY_TOLERANCE * position["entry_price"]:
            new["entry_price"] = h["avg_price"]
        if new and fx:
            new["value_ils"] = h["qty"] * price * fx
            new["fx_to_ils"] = fx
        if new:
            plan.updates.append((position, new))
    gone = [p for t, p in sorted(mine.items()) if t not in holdings and t not in excluded]
    if len(gone) > removal_cap:
        plan.held_back = [p["ticker"] for p in gone]
    else:
        plan.removes = gone
    return plan


def apply_plan(db: Any, plan: Plan, purge: Callable[[sqlite3.Connection, int], None]) -> None:
    """Write the plan.  Each change is its own transaction; a removal also purges the stop record, log and holds."""
    from stop_engine import build_policy_snapshot
    settings = db.get_settings()["settings"]
    for values in plan.adds:
        db.create_active({**values, "policy_snapshot": build_policy_snapshot(values["atr"], settings)})
    for position, new in plan.updates:
        entry = new.pop("entry_price", None)
        db.update_active(position["id"], new)
        if entry is not None:                                   # entry_price is not in update_active's field list
            with db.connect() as conn:
                conn.execute("UPDATE active_positions SET entry_price = ? WHERE id = ?", (entry, position["id"]))
    for position in plan.removes:
        db.delete_active(position["id"], after_delete=purge)


def format_message(plan: Plan) -> str | None:
    if not plan.changed:
        return None
    lines = ["🔄 <b>Synced from your portfolio bot</b>"]
    if plan.adds:
        lines.append("➕ New: " + ", ".join(a["ticker"] for a in plan.adds) + " (chart stops from tonight's review)")
    if plan.removes:
        lines.append("➖ Removed, no longer held: " + ", ".join(p["ticker"] for p in plan.removes))
    if plan.updates:
        lines.append("✏️ Shares or average price updated: " + ", ".join(p["ticker"] for p, _ in plan.updates))
    if plan.held_back:
        lines.append("⚠️ Not removed (too many at once, check the bot's import): " + ", ".join(plan.held_back))
    if plan.skipped:
        lines.append("⚠️ Could not add (no price history): " + ", ".join(plan.skipped))
    if plan.error:
        lines.append("⚠️ " + plan.error)
    return "\n".join(lines)


def sync(db_path: str | Path, *, bot_db: str | Path | None = None, dry_run: bool = False,
         downloader: Callable[..., Any] | None = None) -> Plan | None:
    """Run one sync.  Returns None when no bot database is configured (nothing to do)."""
    import eod_stops
    from database import Database

    bot_db = bot_db or os.environ.get("STOCK_BOT_DB")
    if not bot_db or not Path(bot_db).exists():
        return None
    db = Database(db_path)
    source = read_bot_holdings(bot_db)
    current = db.list_active()
    mine = {p["ticker"].upper() for p in current}
    need_atr = [t for t in source["holdings"] if t not in mine]
    bars = eod_stops.download(need_atr, downloader) if need_atr else {}

    def atr_for(ticker: str) -> float | None:
        df = bars.get(ticker)
        if df is None or len(df) < 20:
            return None
        value = float(eod_stops.atr(df).iloc[-1])
        return value if value > 0 else None

    fallback_fx = next((p["fx_to_ils"] for p in current if p.get("currency") == "USD" and p.get("fx_to_ils")), None)
    plan = plan_sync(source, current, atr_for=atr_for, fallback_fx=fallback_fx)
    if not dry_run and not plan.error:
        apply_plan(db, plan, eod_stops.purge_position)
    return plan
