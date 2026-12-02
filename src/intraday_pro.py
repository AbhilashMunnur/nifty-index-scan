"""Intraday Buy Pro and Intraday Buy and Sell Pro.

Both read the 10:00 PCR rank on its own history. A base rank only.
BankNifty, then Sensex, then Nifty. Entry is the 10:05 open.
Buy Pro buys one option and exits at 15:15, sized from a fresh ₹1 Cr.
Buy and Sell Pro is 3 long lots at ATM and 1 short lot at ITM2, exits at 15:25,
and compounds a ₹1 Cr stake inside the calendar year.
Live broker orders stay off. The overnight Master books are not changed.
"""

from __future__ import annotations

import json
from datetime import date, datetime, time
from pathlib import Path

from src.master_strategy import margin_per_lot
from src.option_buy_strategy import STARTING_CAPITAL, size_slip
from src.paths import ROOT

BUY_NAME = "Intraday Buy Pro"
RATIO_NAME = "Intraday Buy and Sell Pro"
BUY_BOOK = ROOT / "data" / "intraday_buy_pro_book.json"
RATIO_BOOK = ROOT / "data" / "intraday_ratio_pro_book.json"
PCR_PATH = ROOT / "data" / "intraday_pro_pcr_1000.json"
DECISION_PATH = ROOT / "data" / "intraday_pro_decision.json"
BUY_INTENT = ROOT / "data" / "intraday_buy_pro_intents.jsonl"
RATIO_INTENT = ROOT / "data" / "intraday_ratio_pro_intents.jsonl"

FIRST_DAY = date(2026, 12, 3)
SIGNAL_CLOCK = "10:00"
ENTRY_CLOCK = "10:05"
BUY_EXIT = "15:15"
RATIO_EXIT = "15:25"
ENTRY_AT = time(10, 5)
BUY_EXIT_AT = time(15, 15)
RATIO_EXIT_AT = time(15, 25)
ENTRY_LATE_UNTIL = time(10, 25)
LONG_UNITS = 3
SHORT_UNITS = 1


def allowed(day: date) -> bool:
    return day >= FIRST_DAY


def long_short(side: str) -> tuple[str, str]:
    """Buy rank is long the call and short the put. Sell rank is the reverse."""
    if side == "Buy":
        return "CE", "PE"
    return "PE", "CE"


def size_three_to_one(
    equity: float,
    raw_long: float,
    raw_short: float,
    spot: float,
    lot_size: int,
    symbol: str,
) -> dict | None:
    """3 long lots for each 1 short lot. Size-slip, no lot cap. The short strike is chosen by the caller."""
    if equity <= 0 or raw_long <= 0 or raw_short <= 0 or lot_size < 1:
        return None
    margin = margin_per_lot(symbol, spot, lot_size)
    rough = LONG_UNITS * (raw_long + 2.0) * lot_size + SHORT_UNITS * margin
    if rough <= 0:
        return None
    k = max(1, int(equity // rough))
    sized = None
    for _ in range(8):
        sized = _quote(k, raw_long, raw_short, lot_size, symbol, margin)
        if sized is None:
            return None
        new_k = int(equity // (sized["capital_used"] / k))
        if new_k < 1:
            return None
        if new_k == k:
            break
        k = new_k
    while sized and k > 1 and sized["capital_used"] > equity + 1:
        k -= 1
        sized = _quote(k, raw_long, raw_short, lot_size, symbol, margin)
    if sized is None or sized["capital_used"] > equity + 1 or k < 1:
        return None
    return sized


def _quote(k: int, raw_long: float, raw_short: float, lot_size: int, symbol: str, margin: float) -> dict | None:
    buy_lots = LONG_UNITS * k
    sell_lots = SHORT_UNITS * k
    slip_long = size_slip(buy_lots, symbol)
    slip_short = size_slip(sell_lots, symbol)
    long_entry = round(raw_long + slip_long, 2)
    short_entry = round(max(0.05, raw_short - slip_short), 2)
    need = buy_lots * long_entry * lot_size + sell_lots * margin
    if need <= 0:
        return None
    return {
        "k": k,
        "buy_lots": buy_lots,
        "sell_lots": sell_lots,
        "slip_long": round(slip_long, 4),
        "slip_short": round(slip_short, 4),
        "long_entry": long_entry,
        "short_entry": short_entry,
        "capital_used": round(need + 1e-9, 2),
        "margin_per_lot": round(margin, 2),
    }


def exit_due(position: dict, at: datetime, exit_at: time) -> bool:
    """Same-day exit at the clock. A position left open is closed on the next run."""
    entry_on = date.fromisoformat(str(position["entry_date"]))
    if at.date() > entry_on:
        return True
    return at.date() == entry_on and at.time() >= exit_at


def load_decision(path: Path = DECISION_PATH) -> dict | None:
    if not path.exists():
        return None
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    days = [row for row in (body.get("days") or []) if isinstance(row, dict)]
    return days[-1] if days else None


def record_morning(
    day: date,
    checked_at: datetime,
    readings: list[dict],
    *,
    buy_taken: bool,
    buy_trade: dict | None,
    buy_note: str,
    ratio_taken: bool,
    ratio_trade: dict | None,
    ratio_note: str,
    path: Path = DECISION_PATH,
) -> dict:
    """Morning check only. This file is not the 14:00 paper decision."""
    from src.paper_decision import script_reason

    row = {
        "day": day.isoformat(),
        "checked_at": checked_at.strftime("%Y-%m-%d %H:%M:%S"),
        "scripts": [
            {
                "script": item.get("script"),
                "spot": item.get("spot"),
                "pcr": item.get("pcr"),
                "rank": item.get("rank"),
                "tier": item.get("tier") or "",
                "side": item.get("side") or "",
                "expiry": item.get("expiry") or "",
                "reason": script_reason(
                    str(item.get("script") or ""),
                    item.get("rank"),
                    item.get("tier"),
                    item.get("side"),
                ),
            }
            for item in readings
        ],
        "buy": {
            "taken": bool(buy_taken),
            "summary": _summary(BUY_NAME, buy_taken, readings, buy_trade, buy_note),
        },
        "ratio": {
            "taken": bool(ratio_taken),
            "summary": _summary(RATIO_NAME, ratio_taken, readings, ratio_trade, ratio_note),
        },
    }
    body = {}
    if path.exists():
        try:
            body = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            body = {}
    days = [item for item in (body.get("days") or []) if isinstance(item, dict) and item.get("day") != row["day"]]
    days.append(row)
    days.sort(key=lambda item: str(item.get("day") or ""))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"updated_at": row["checked_at"], "days": days[-20:]}, indent=2) + "\n",
        encoding="utf-8",
    )
    return row


def _summary(name: str, taken: bool, readings: list[dict], trade: dict | None, note: str) -> str:
    from src.paper_decision import script_reason

    if taken and trade:
        rank = trade.get("pcr_rank")
        shown = f"{float(rank) * 100:.1f}%" if rank is not None else "n/a"
        return (
            f"Position taken. Entry {trade.get('entry_clock') or ENTRY_CLOCK}. "
            f"Base {trade.get('side') or ''} {trade.get('script') or ''} at rank {shown}."
        )
    if note:
        return note
    reasons = [
        script_reason(str(row.get("script") or ""), row.get("rank"), row.get("tier"), row.get("side"))
        for row in readings
    ]
    bases = [row for row in readings if row.get("tier") == "base"]
    if not bases and any(row.get("tier") == "filler" for row in readings):
        return f"No position. {name} takes a base rank only. " + " ".join(reasons)
    return "No position. " + " ".join(reasons)
