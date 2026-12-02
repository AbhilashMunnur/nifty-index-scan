#!/usr/bin/env python3
"""Morning paper books. Live orders stay off.

The entry job wakes at 09:50, reads the 10:00 PCR, and fills at 10:05.
The exit job wakes at 15:10, closes Buy Pro at 15:15 and Buy and Sell Pro at 15:25.
A late run still uses those opens. It does not use a later price.
Books start 3 December 2026. Earlier sessions only save the 10:00 rank.
"""

from __future__ import annotations

import sys
from datetime import datetime, time as clock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.broker_adapter import PaperBroker  # noqa: E402
from src.clock_fill import wait_until  # noqa: E402
from src.intraday_pro import (  # noqa: E402
    BUY_EXIT_AT,
    BUY_INTENT,
    BUY_NAME,
    ENTRY_AT,
    FIRST_DAY,
    RATIO_EXIT_AT,
    RATIO_INTENT,
    RATIO_NAME,
    allowed,
    record_morning,
)
from src.intraday_pro_book import IntradayBuyBook, IntradayRatioBook  # noqa: E402
from src.intraday_pro_live import collect_morning, run_buy_tick, run_ratio_tick  # noqa: E402
from src.market import IndexMarket  # noqa: E402
from src.master_live import LIVE_SCRIPTS, _atm_legs, _hedged_legs, now_ist  # noqa: E402
from src.option_buy_strategy import pick_base_signal  # noqa: E402
from src.paper_decision import trade_opened_on  # noqa: E402
from src.scan_slots import is_trading_day  # noqa: E402
from src.universe import require_index  # noqa: E402

SIGNAL_READY = clock(10, 0, 8)
OPEN_WAIT = 90


def _phase(at: datetime) -> str:
    t = at.time()
    if clock(9, 40) <= t < ENTRY_AT:
        return "entry_arm"
    if ENTRY_AT <= t <= clock(10, 25):
        return "entry_late"
    if clock(15, 0) <= t < BUY_EXIT_AT:
        return "buy_exit_arm"
    if BUY_EXIT_AT <= t < RATIO_EXIT_AT:
        return "between_exits"
    if RATIO_EXIT_AT <= t <= clock(15, 40):
        return "ratio_exit_late"
    return "off"


def _restamp(market, legs: dict | None) -> dict | None:
    if not legs:
        return None
    spec = require_index(legs["script"])
    quotes = market._fetch_option_quotes(spec.fno_exchange, [legs["call_token"], legs["put_token"]])
    call_px = (quotes.get(legs["call_token"]) or {}).get("ltp")
    put_px = (quotes.get(legs["put_token"]) or {}).get("ltp")
    if call_px is None or put_px is None:
        return legs
    legs = dict(legs)
    legs["call_ltp"] = float(call_px)
    legs["put_ltp"] = float(put_px)
    legs["stamped"] = True
    print(f"  10:05 snapshot {legs['script']} CE {legs['call_ltp']:.2f} PE {legs['put_ltp']:.2f}")
    return legs


def _one_pin(market, pos: dict) -> dict | None:
    token = str(pos.get("token") or "")
    if not token or token == "hist":
        return None
    spec = require_index(pos["script"])
    quotes = market._fetch_option_quotes(spec.fno_exchange, [token])
    px = (quotes.get(token) or {}).get("ltp")
    if px is None:
        return None
    print(f"  15:15 snapshot {pos['script']} {pos['opt_side']} {float(px):.2f}")
    return {"stamped": True, "ltp": float(px), "token": token}


def _pair_pin(market, pos: dict) -> dict | None:
    call = pos.get("long_token") if pos.get("long_opt") == "CE" else pos.get("short_token")
    put = pos.get("long_token") if pos.get("long_opt") == "PE" else pos.get("short_token")
    if not call or not put:
        return None
    spec = require_index(pos["script"])
    quotes = market._fetch_option_quotes(spec.fno_exchange, [str(call), str(put)])
    call_px = (quotes.get(str(call)) or {}).get("ltp")
    put_px = (quotes.get(str(put)) or {}).get("ltp")
    if call_px is None or put_px is None:
        return None
    print(f"  15:25 snapshot {pos['script']} CE {float(call_px):.2f} PE {float(put_px):.2f}")
    return {"stamped": True, "call_ltp": float(call_px), "put_ltp": float(put_px), "script": pos["script"]}


def _note(lines: list[str]) -> str:
    text = "\n".join(lines)
    if "not published" in text or "entry held" in text:
        return "A base rank was present. The option open was not out yet, so no position was booked."
    if "entry failed" in text or "quote missing" in text:
        return "A base rank was present. The option quote was missing, so no position was booked."
    if "cannot size" in text:
        return "A base rank was present. The stake could not buy the option, so no position was booked."
    return ""


def _record(at: datetime, readings: list[dict], buy_lines: list[str], ratio_lines: list[str]) -> None:
    if not readings and allowed(at.date()):
        return
    buy = IntradayBuyBook()
    ratio = IntradayRatioBook()
    buy_trade = trade_opened_on(buy, at.date())
    ratio_trade = trade_opened_on(ratio, at.date())
    early = "" if allowed(at.date()) else f"Intraday books start {FIRST_DAY.strftime('%d %b %Y')}. No entry before that."
    record_morning(
        at.date(),
        at,
        readings,
        buy_taken=buy_trade is not None,
        buy_trade=buy_trade,
        buy_note=early or ("" if buy_trade else _note(buy_lines)),
        ratio_taken=ratio_trade is not None,
        ratio_trade=ratio_trade,
        ratio_note=early or ("" if ratio_trade else _note(ratio_lines)),
    )


def _run_entries(market, at: datetime, candidates, pinned_buy, pinned_ratio) -> tuple[list[str], list[str]]:
    print(f"\n--- {BUY_NAME} ---")
    buy_lines = []
    for line in run_buy_tick(
        market, IntradayBuyBook(), PaperBroker(log_path=BUY_INTENT), at,
        candidates=candidates, pinned_legs=pinned_buy, open_wait=OPEN_WAIT,
    ):
        print(line)
        buy_lines.append(line)
    print(f"\n--- {RATIO_NAME} ---")
    ratio_lines = []
    for line in run_ratio_tick(
        market, IntradayRatioBook(), PaperBroker(log_path=RATIO_INTENT), at,
        candidates=candidates, pinned_legs=pinned_ratio, open_wait=OPEN_WAIT,
    ):
        print(line)
        ratio_lines.append(line)
    return buy_lines, ratio_lines


def _flush_stale(market, at: datetime) -> datetime:
    """A position still open after its exit clock is closed on that clock's open."""
    buy = IntradayBuyBook()
    ratio = IntradayRatioBook()
    if not buy.is_open and not ratio.is_open:
        return at
    print("Closing a position still open after its exit clock.")
    for line in run_buy_tick(market, buy, PaperBroker(log_path=BUY_INTENT), at, open_wait=OPEN_WAIT):
        print(line)
    for line in run_ratio_tick(market, ratio, PaperBroker(log_path=RATIO_INTENT), at, open_wait=OPEN_WAIT):
        print(line)
    return at


def main() -> None:
    at = now_ist()
    buy = IntradayBuyBook()
    ratio = IntradayRatioBook()
    if not is_trading_day(at.date()) and not buy.is_open and not ratio.is_open:
        print(f"{at:%d-%b %Y} is not an NSE session. Intraday books stay idle.")
        return
    phase = _phase(at)
    print(f"\nIntraday books @ {at:%d-%b %Y %H:%M:%S} IST | {phase} | from {FIRST_DAY.isoformat()}")
    market = IndexMarket()
    try:
        if phase in ("entry_arm", "entry_late"):
            print("Login finishes before the 10:00 read.")
            market.client
            market._load_instruments()
            at = _flush_stale(market, at)
            if phase == "entry_arm" and now_ist().time() < SIGNAL_READY:
                print("Waiting until 10:00:08 IST.")
                wait_until(SIGNAL_READY, early_limit_s=25 * 60)
            at = now_ist()
            print("\n--- 10:00 PCR (BankNifty, Sensex, Nifty) ---")
            candidates = collect_morning(market, at.date())
            from src.master_live import LAST_READINGS

            readings = list(LAST_READINGS)
            pinned_buy = None
            pinned_ratio = None
            if phase == "entry_arm" and allowed(at.date()):
                chosen = pick_base_signal(candidates)
                if chosen:
                    print(f"Chosen base {chosen['side']} {chosen['script']}. Waiting for 10:05:00 IST.")
                    if wait_until(ENTRY_AT, early_limit_s=10 * 60):
                        pinned_buy = _atm_legs(market, chosen["script"], float(chosen["spot"]), after=at.date())
                        pinned_ratio = _hedged_legs(
                            market, chosen["script"], float(chosen["spot"]), chosen["side"], after=at.date()
                        )
                        if pinned_buy:
                            pinned_buy["script"] = chosen["script"]
                            pinned_buy = _restamp(market, pinned_buy)
                        else:
                            print(f"Base {chosen['script']} had no ATM quote at 10:05.")
                        if pinned_ratio:
                            pinned_ratio["script"] = chosen["script"]
                            pinned_ratio = _restamp(market, pinned_ratio)
                        else:
                            print(f"Base {chosen['script']} had no ITM2 short quote at 10:05.")
                else:
                    print("No base rank. Filler is not taken.")
                at = now_ist()
            elif not allowed(at.date()):
                print(f"Ranks saved. Entries start {FIRST_DAY.isoformat()}.")
            buy_lines, ratio_lines = _run_entries(market, at, candidates, pinned_buy, pinned_ratio)
            _record(at, readings, buy_lines, ratio_lines)
        elif phase in ("buy_exit_arm", "between_exits", "ratio_exit_late", "off"):
            if phase == "off" and not buy.is_open and not ratio.is_open:
                print("Nothing open. Idle.")
                return
            market.client
            buy_same_day = buy.is_open and buy.position.get("entry_date") == at.date().isoformat()
            if buy.is_open and buy_same_day and at.time() < BUY_EXIT_AT:
                print("Waiting for 15:15:00 IST.")
                if wait_until(BUY_EXIT_AT, early_limit_s=20 * 60):
                    at = now_ist()
            buy_pin = _one_pin(market, buy.position) if buy_same_day and at.time() >= BUY_EXIT_AT else None
            print(f"\n--- {BUY_NAME} ---")
            for line in run_buy_tick(
                market, IntradayBuyBook(), PaperBroker(log_path=BUY_INTENT), at,
                exit_pin=buy_pin, open_wait=OPEN_WAIT,
            ):
                print(line)
            ratio = IntradayRatioBook()
            ratio_same_day = ratio.is_open and ratio.position.get("entry_date") == at.date().isoformat()
            if ratio_same_day and now_ist().time() < RATIO_EXIT_AT:
                print("Waiting for 15:25:00 IST.")
                if wait_until(RATIO_EXIT_AT, early_limit_s=20 * 60):
                    at = now_ist()
            ratio = IntradayRatioBook()
            ratio_same_day = ratio.is_open and ratio.position.get("entry_date") == at.date().isoformat()
            ratio_pin = _pair_pin(market, ratio.position) if ratio_same_day and at.time() >= RATIO_EXIT_AT else None
            print(f"\n--- {RATIO_NAME} ---")
            for line in run_ratio_tick(
                market, IntradayRatioBook(), PaperBroker(log_path=RATIO_INTENT), at,
                exit_pin=ratio_pin, open_wait=OPEN_WAIT,
            ):
                print(line)
        buy = IntradayBuyBook()
        ratio = IntradayRatioBook()
        print("\n=== Ledgers ===")
        print(f"{BUY_NAME}: capital ₹{buy.capital:,.0f} | realised ₹{buy.realised_pnl:,.0f} | open={buy.is_open}")
        print(f"{RATIO_NAME}: capital ₹{ratio.capital:,.0f} | realised ₹{ratio.realised_pnl:,.0f} | open={ratio.is_open}")
    finally:
        market.close()


if __name__ == "__main__":
    main()
