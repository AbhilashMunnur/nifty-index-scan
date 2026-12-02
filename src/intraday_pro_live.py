"""Morning paper ticks. Entry 10:05. Exits 15:15 and 15:25 the same day.

A missing quote is a skip. The other clock is not used as a substitute.
The 10:00 rank is stored in its own file, never in the 14:00 history.
"""

from __future__ import annotations

from datetime import date, datetime, time

from src.broker_adapter import OrderIntent, PaperBroker
from src.intraday_pro import (
    BUY_EXIT,
    BUY_EXIT_AT,
    BUY_INTENT,
    BUY_NAME,
    ENTRY_AT,
    ENTRY_CLOCK,
    ENTRY_LATE_UNTIL,
    FIRST_DAY,
    PCR_PATH,
    RATIO_EXIT,
    RATIO_EXIT_AT,
    RATIO_INTENT,
    RATIO_NAME,
    SIGNAL_CLOCK,
    allowed,
    exit_due,
    long_short,
)
from src.intraday_pro_book import IntradayBuyBook, IntradayRatioBook
from src.master_live import LIVE_SCRIPTS, _atm_legs, _hedged_legs, _pinned_open, collect_signals
from src.option_buy_live import _official_raw
from src.option_buy_strategy import pick_base_signal


def collect_morning(market, day: date, scripts: tuple[str, ...] = LIVE_SCRIPTS) -> list[dict]:
    return collect_signals(
        market,
        scripts,
        day,
        history_path=PCR_PATH,
        signal_clock=SIGNAL_CLOCK,
    )


def _in_entry(at: datetime) -> bool:
    return ENTRY_AT <= at.time() <= ENTRY_LATE_UNTIL


def _leg(legs: dict, opt: str) -> tuple[str, str, float] | None:
    if opt == "CE":
        return legs["call_symbol"], legs["call_token"], float(legs["call_ltp"])
    if opt == "PE":
        return legs["put_symbol"], legs["put_token"], float(legs["put_ltp"])
    return None


def _raw_one(market, script: str, token: str, stamp: datetime, pin: dict | None, wait: float, label: str):
    return _official_raw(market, script, token, stamp, pin, wait, label)


def run_buy_tick(
    market,
    book: IntradayBuyBook | None = None,
    broker=None,
    at: datetime | None = None,
    candidates: list[dict] | None = None,
    pinned_legs: dict | None = None,
    exit_pin: dict | None = None,
    open_wait: float = 90,
) -> list[str]:
    book = book or IntradayBuyBook()
    broker = broker or PaperBroker(log_path=BUY_INTENT)
    at = at or datetime.now()
    lines = [f"{BUY_NAME} tick {at:%d-%b %H:%M} IST"]
    if book.is_open and exit_due(book.position, at, BUY_EXIT_AT):
        pos = book.position
        stamp = datetime.combine(date.fromisoformat(pos["entry_date"]), BUY_EXIT_AT)
        pin = exit_pin if exit_pin and exit_pin.get("token") == pos.get("token") else None
        raw, source = _raw_one(market, pos["script"], str(pos.get("token") or ""), stamp, pin, open_wait, "15:15 snapshot")
        if raw is None:
            lines.append(f"  open {pos['script']}: 15:15 open not published yet — exit held")
            return lines
        lines.append(f"  {book.exit(day=at.date() if at.date() == stamp.date() else stamp.date(), raw_open=raw, clock=BUY_EXIT)} | {source}")
        broker.place(OrderIntent("Sell", pos["symbol"], pos["token"], int(pos["qty"]), raw, product="INTRADAY", tag="intraday_buy", note="exit"))
        if not _in_entry(at) or book.entered_on(at.date()):
            return lines
    elif book.is_open:
        lines.append(f"  open Buy {book.position['opt_side']} {book.position['script']} | exit {BUY_EXIT}")
        return lines

    if not _in_entry(at):
        lines.append(f"  idle @ {at:%H:%M} (signal {SIGNAL_CLOCK}, entry {ENTRY_CLOCK}, exit {BUY_EXIT})")
        return lines
    if not allowed(at.date()):
        lines.append(f"  paper starts {FIRST_DAY.isoformat()}. Rank may be saved. No entry.")
        return lines
    if book.entered_on(at.date()):
        lines.append("  already traded today")
        return lines
    sig = pick_base_signal(candidates or [])
    if not sig:
        lines.append("  no base rank. Filler is not taken.")
        return lines
    legs = pinned_legs if pinned_legs and pinned_legs.get("script") == sig["script"] else _atm_legs(
        market, sig["script"], float(sig["spot"]), after=at.date()
    )
    if not legs:
        lines.append(f"  entry failed — ATM quote missing for {sig['script']}")
        return lines
    got = _leg(legs, "CE" if sig["side"] == "Buy" else "PE")
    if not got:
        lines.append("  entry failed — option quote missing")
        return lines
    symbol, token, stale = got
    pin = {"stamped": True, "ltp": stale} if legs is pinned_legs and legs.get("stamped") else None
    raw, source = _raw_one(
        market, sig["script"], token, datetime.combine(at.date(), ENTRY_AT), pin, open_wait, "10:05 snapshot"
    )
    if raw is None:
        lines.append("  entry held — 10:05 open not published yet")
        return lines
    msg = book.enter(
        script=sig["script"],
        side=sig["side"],
        day=at.date(),
        spot=float(sig["spot"]),
        pcr=float(sig["pcr"]),
        pcr_rank=float(sig["rank"]),
        symbol=symbol,
        token=token,
        raw_open=raw,
        strike=int(legs["strike"]),
        expiry=str(legs["expiry"]),
        lot_size=int(legs["lot_size"]),
    )
    lines.append(f"  {msg} | {source}")
    if book.is_open:
        broker.place(
            OrderIntent("Buy", symbol, token, int(book.position["qty"]), raw, product="INTRADAY", tag="intraday_buy", note="entry")
        )
    return lines


def run_ratio_tick(
    market,
    book: IntradayRatioBook | None = None,
    broker=None,
    at: datetime | None = None,
    candidates: list[dict] | None = None,
    pinned_legs: dict | None = None,
    exit_pin: dict | None = None,
    open_wait: float = 90,
) -> list[str]:
    book = book or IntradayRatioBook()
    broker = broker or PaperBroker(log_path=RATIO_INTENT)
    at = at or datetime.now()
    lines = [f"{RATIO_NAME} tick {at:%d-%b %H:%M} IST"]
    if book.is_open and exit_due(book.position, at, RATIO_EXIT_AT):
        pos = book.position
        stamp = datetime.combine(date.fromisoformat(pos["entry_date"]), RATIO_EXIT_AT)
        call_raw, put_raw, source = _pinned_open(
            market,
            pos["script"],
            str(pos.get("long_token") if pos["long_opt"] == "CE" else pos.get("short_token")),
            str(pos.get("long_token") if pos["long_opt"] == "PE" else pos.get("short_token")),
            stamp,
            exit_pin,
            open_wait,
            "15:25 snapshot",
        )
        if call_raw is None or put_raw is None:
            lines.append(f"  open {pos['script']}: 15:25 open not published yet — exit held")
            return lines
        long_raw = call_raw if pos["long_opt"] == "CE" else put_raw
        short_raw = put_raw if pos["short_opt"] == "PE" else call_raw
        lines.append(
            f"  {book.exit(day=stamp.date(), long_raw=long_raw, short_raw=short_raw, clock=RATIO_EXIT)} | {source}"
        )
        if book.closed:
            closed = book.closed[-1]
            broker.place(OrderIntent("Sell", closed["long_symbol"], closed["long_token"], int(closed["long_lots"]) * int(closed["lot_size"]), long_raw, product="INTRADAY", tag="intraday_ratio", note="exit long"))
            broker.place(OrderIntent("Buy", closed["short_symbol"], closed["short_token"], int(closed["short_lots"]) * int(closed["lot_size"]), short_raw, product="INTRADAY", tag="intraday_ratio", note="exit short"))
        if not _in_entry(at) or book.entered_on(at.date()):
            return lines
    elif book.is_open:
        pos = book.position
        lines.append(
            f"  open {pos['side']} {pos['script']} {pos['long_lots']} long {pos['long_opt']} / "
            f"{pos['short_lots']} short {pos['short_opt']} | exit {RATIO_EXIT}"
        )
        return lines

    if not _in_entry(at):
        lines.append(f"  idle @ {at:%H:%M} (signal {SIGNAL_CLOCK}, entry {ENTRY_CLOCK}, exit {RATIO_EXIT})")
        return lines
    if not allowed(at.date()):
        lines.append(f"  paper starts {FIRST_DAY.isoformat()}. Rank may be saved. No entry.")
        return lines
    if book.entered_on(at.date()):
        lines.append("  already traded today")
        return lines
    sig = pick_base_signal(candidates or [])
    if not sig:
        lines.append("  no base rank. Filler is not taken.")
        return lines
    legs = pinned_legs if pinned_legs and pinned_legs.get("script") == sig["script"] else _hedged_legs(
        market, sig["script"], float(sig["spot"]), sig["side"], after=at.date()
    )
    if not legs:
        lines.append(f"  entry failed — ATM long or ITM2 short quote missing for {sig['script']}")
        return lines
    long_opt, short_opt = long_short(sig["side"])
    long_leg = _leg(legs, long_opt)
    short_leg = _leg(legs, short_opt)
    if not long_leg or not short_leg:
        lines.append("  entry failed — option quote missing")
        return lines
    stamp = datetime.combine(at.date(), ENTRY_AT)
    pin = legs if legs is pinned_legs and legs.get("stamped") else None
    call_raw, put_raw, source = _pinned_open(
        market,
        sig["script"],
        legs["call_token"],
        legs["put_token"],
        stamp,
        pin,
        open_wait,
        "10:05 snapshot",
    )
    if call_raw is None or put_raw is None:
        lines.append("  entry held — 10:05 open not published yet")
        return lines
    long_raw = call_raw if long_opt == "CE" else put_raw
    short_raw = put_raw if short_opt == "PE" else call_raw
    msg = book.enter(
        script=sig["script"],
        side=sig["side"],
        day=at.date(),
        spot=float(sig["spot"]),
        pcr=float(sig["pcr"]),
        pcr_rank=float(sig["rank"]),
        strike=int(legs["strike"]),
        call_strike=int(legs.get("call_strike") or legs["strike"]),
        put_strike=int(legs.get("put_strike") or legs["strike"]),
        expiry=str(legs["expiry"]),
        lot_size=int(legs["lot_size"]),
        long_symbol=long_leg[0],
        long_token=long_leg[1],
        long_raw=long_raw,
        short_symbol=short_leg[0],
        short_token=short_leg[1],
        short_raw=short_raw,
    )
    lines.append(f"  {msg} | {source}")
    if book.is_open:
        pos = book.position
        lot = int(pos["lot_size"])
        broker.place(OrderIntent("Buy", pos["long_symbol"], pos["long_token"], int(pos["long_lots"]) * lot, long_raw, product="INTRADAY", tag="intraday_ratio", note="entry long"))
        broker.place(OrderIntent("Sell", pos["short_symbol"], pos["short_token"], int(pos["short_lots"]) * lot, short_raw, product="INTRADAY", tag="intraday_ratio", note="entry short"))
    return lines
