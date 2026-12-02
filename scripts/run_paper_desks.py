#!/usr/bin/env python3
"""Run both Master paper desks once (synthetic + option-buy). Live orders stay off."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from datetime import time as clock  # noqa: E402

from src.broker_adapter import PaperBroker, get_broker  # noqa: E402
from src.clock_fill import paper_phase, wait_until  # noqa: E402
from src.market import IndexMarket  # noqa: E402
from src.master_book import MasterBook  # noqa: E402
from src.master_live import (  # noqa: E402
    LIVE_SCRIPTS,
    _atm_legs,
    _hedged_legs,
    _load_pending as load_master_pending,
    _position_marks,
    collect_signals,
    now_ist,
    run_master_tick,
)
from src.master_strategy import PCR_PATH_1500, SECOND_SIGNAL_CLOCK, pick_signal  # noqa: E402
from src.option_buy_book import OptionBuyBook  # noqa: E402
from src.option_buy_live import _load_pending as load_option_pending  # noqa: E402
from src.option_buy_live import run_option_buy_tick  # noqa: E402
from src.option_buy_strategy import INTENT_LOG, pick_base_signal  # noqa: E402
from src.scan_slots import is_trading_day  # noqa: E402
from src.seed_pcr_history import seed_master_pcr_history  # noqa: E402
from src.universe import require_index  # noqa: E402

# The entry job starts at 13:50 and the exit job at 14:50. This process
# finishes login and the three-script scan first, then waits for the print.
# A start that misses 14:05 still fills that open, not a later price.
OPEN_WAIT_SECONDS = 90
SIGNAL_READY = clock(14, 0, 8)


def _signal_for(day, pending: dict | None, candidates: list[dict] | None, pick) -> dict | None:
    """Same choice the tick will make: today's saved signal, else this collect."""
    if pending and pending.get("day") == day.isoformat():
        return pending
    chosen = pick(candidates or [])
    if chosen:
        chosen = dict(chosen)
        chosen["day"] = day.isoformat()
    return chosen


def _legs_for(market, sig: dict | None, day, *, hedged: bool = False) -> dict | None:
    if not sig:
        return None
    if hedged:
        legs = _hedged_legs(market, sig["script"], float(sig["spot"]), sig["side"], after=day)
    else:
        legs = _atm_legs(market, sig["script"], float(sig["spot"]), after=day)
    if not legs:
        return None
    legs = dict(legs)
    legs["script"] = sig["script"]
    legs["stamped"] = False
    return legs


def _restamp(market, legs: dict | None, when: str = "14:05") -> dict | None:
    """Quote the already chosen contracts the moment the clock is reached."""
    if not legs:
        return None
    spec = require_index(legs["script"])
    tokens = [legs["call_token"], legs["put_token"]]
    quotes = market._fetch_option_quotes(spec.fno_exchange, tokens)
    call_px = (quotes.get(legs["call_token"]) or {}).get("ltp")
    put_px = (quotes.get(legs["put_token"]) or {}).get("ltp")
    legs = dict(legs)
    if call_px is None or put_px is None:
        return legs
    legs["call_ltp"] = float(call_px)
    legs["put_ltp"] = float(put_px)
    legs["stamped"] = True
    print(
        f"  {when} snapshot {legs['script']} CE {legs['call_ltp']:.2f} "
        f"PE {legs['put_ltp']:.2f}"
    )
    return legs


def _exit_pins(market) -> tuple[dict | None, dict | None]:
    """LTP of the open contracts at 15:00, used only if the 15:00 bar is late."""
    syn = MasterBook()
    ob = OptionBuyBook()
    syn_pin = None
    if syn.is_open:
        pos = syn.position
        marks = _position_marks(market, pos)
        if marks:
            syn_pin = {
                "script": pos["script"],
                "call_ltp": marks[0],
                "put_ltp": marks[1],
                "stamped": True,
            }
            print(f"  15:00 snapshot {pos['script']} CE {marks[0]:.2f} PE {marks[1]:.2f}")
    ob_pin = None
    if ob.is_open:
        pos = ob.position
        token = str(pos.get("token") or "")
        if token and token != "hist":
            spec = require_index(pos["script"])
            quotes = market._fetch_option_quotes(spec.fno_exchange, [token])
            px = (quotes.get(token) or {}).get("ltp")
            if px is not None:
                ob_pin = {"script": pos["script"], "ltp": float(px), "stamped": True, "token": token}
                print(f"  15:00 snapshot {pos['script']} {pos['opt_side']} {float(px):.2f}")
    return syn_pin, ob_pin


def _second_base(market, at):
    """15:00 base check. A book that already traded today stays as it is."""
    day = at.date()
    print("\n--- 15:00 base check (filler at 15:00 is not taken) ---")
    candidates = collect_signals(
        market,
        LIVE_SCRIPTS,
        day,
        history_path=PCR_PATH_1500,
        signal_clock=SECOND_SIGNAL_CLOCK,
    )
    bases = [row for row in candidates if row.get("tier") == "base"]
    syn = MasterBook()
    ob = OptionBuyBook()
    want_syn = not syn.is_open and not syn.entered_on(day)
    want_opt = not ob.is_open and not ob.entered_on(day)
    pinned_synth = _legs_for(market, _signal_for(day, None, bases, pick_signal), day, hedged=True) if want_syn else None
    pinned_opt = _legs_for(market, _signal_for(day, None, bases, pick_base_signal), day) if want_opt else None
    if pinned_synth or pinned_opt:
        names = []
        if pinned_synth:
            names.append(f"synthetic {pinned_synth['script']}")
        if pinned_opt:
            names.append(f"option-buy {pinned_opt['script']}")
        print("15:00 base: " + ", ".join(names) + ". Waiting for 15:05:00 IST.")
        if wait_until(clock(15, 5), early_limit_s=10 * 60):
            if pinned_synth:
                pinned_synth = _restamp(market, pinned_synth, "15:05")
            if pinned_opt:
                pinned_opt = _restamp(market, pinned_opt, "15:05")
        at = now_ist()
    elif not bases:
        print("15:00 base: no script qualified.")
    synth_lines: list[str] = []
    option_lines: list[str] = []
    if want_syn:
        print("\n--- Master Pro Synthetic 15:05 ---")
        for line in run_master_tick(
            market,
            MasterBook(),
            get_broker("paper"),
            at,
            candidates=bases,
            pinned_legs=pinned_synth,
            open_wait=OPEN_WAIT_SECONDS,
            fill_at=clock(15, 5),
        ):
            print(line)
            synth_lines.append(line)
    if want_opt:
        print("\n--- Master Pro Buying 15:05 ---")
        for line in run_option_buy_tick(
            market,
            OptionBuyBook(),
            PaperBroker(log_path=INTENT_LOG),
            at,
            candidates=bases,
            pinned_legs=pinned_opt,
            open_wait=OPEN_WAIT_SECONDS,
            fill_at=clock(15, 5),
        ):
            print(line)
            option_lines.append(line)
    return at, synth_lines, option_lines


def main() -> None:
    at = now_ist()
    if not is_trading_day(at.date()):
        print(f"{at:%d-%b %Y} is not an NSE session. Paper desks stay idle.")
        return
    phase = paper_phase(at)
    in_exit_fill = clock(15, 0) <= at.time() <= clock(15, 25)
    run_second = phase == "exit_arm" or in_exit_fill
    if phase == "off" and not in_exit_fill:
        added = seed_master_pcr_history()
        if any(added.values()):
            print("PCR seeded:", {k: v for k, v in added.items() if v})
    market = IndexMarket()
    try:
        print(f"\nPaper desks @ {at:%d-%b %Y %H:%M:%S} IST | scripts={LIVE_SCRIPTS} | {phase}")
        candidates = None
        pinned_synth = None
        pinned_opt = None
        exit_synth = None
        exit_opt = None
        if phase == "entry_arm":
            print("Login and the instrument list finish before the 14:05 print.")
            market.client
            market._load_instruments()
            if now_ist().time() < SIGNAL_READY:
                print("Waiting until 14:00:08 IST so BankNifty, Sensex, and Nifty are read after that bar.")
                wait_until(SIGNAL_READY, early_limit_s=25 * 60)
            at = now_ist()
            print("\n--- Master PCR collect (BankNifty, Sensex, Nifty) ---")
            candidates = collect_signals(market, LIVE_SCRIPTS, at.date())
            day = at.date()
            pinned_synth = _legs_for(
                market,
                _signal_for(day, load_master_pending(), candidates, pick_signal),
                day,
                hedged=True,
            )
            pinned_opt = _legs_for(
                market,
                _signal_for(day, load_option_pending(), candidates, pick_base_signal),
                day,
            )
            if pinned_synth or pinned_opt:
                names = []
                if pinned_synth:
                    names.append(f"synthetic {pinned_synth['script']}")
                if pinned_opt:
                    names.append(f"option-buy {pinned_opt['script']}")
                print(
                    "Chosen: "
                    + ", ".join(names)
                    + ". Waiting for 14:05:00 IST to take the position."
                )
                if wait_until(clock(14, 5), early_limit_s=10 * 60):
                    if pinned_synth:
                        pinned_synth = _restamp(market, pinned_synth)
                    if pinned_opt:
                        pinned_opt = _restamp(market, pinned_opt)
                at = now_ist()
        elif phase == "entry_late":
            print("\n--- Master PCR collect (14:05 open is still the fill) ---")
            candidates = collect_signals(market, LIVE_SCRIPTS, at.date())
        elif phase == "exit_arm":
            print("Login now, then wait for 15:00:00 IST so the exit is that print.")
            market.client
            if wait_until(clock(15, 0), early_limit_s=25 * 60):
                exit_synth, exit_opt = _exit_pins(market)
            at = now_ist()

        print("\n--- Master Pro Synthetic (14:00 base+filler) ---")
        synth_lines = []
        for line in run_master_tick(
            market,
            MasterBook(),
            get_broker("paper"),
            at,
            candidates=candidates,
            pinned_legs=pinned_synth,
            exit_pin=exit_synth,
            open_wait=OPEN_WAIT_SECONDS,
        ):
            print(line)
            synth_lines.append(line)

        print("\n--- Master Pro Buying (14:00 base) ---")
        option_lines = []
        for line in run_option_buy_tick(
            market,
            OptionBuyBook(),
            PaperBroker(log_path=INTENT_LOG),
            at,
            candidates=candidates,
            pinned_legs=pinned_opt,
            exit_pin=exit_opt,
            open_wait=OPEN_WAIT_SECONDS,
        ):
            print(line)
            option_lines.append(line)

        from src.master_live import LAST_READINGS, LAST_READINGS_1500
        from src.paper_decision import add_second_clock, commit_session

        if run_second:
            at, extra_synth, extra_option = _second_base(market, at)
            synth_lines.extend(extra_synth)
            option_lines.extend(extra_option)
            add_second_clock(
                at,
                LAST_READINGS_1500,
                MasterBook(),
                OptionBuyBook(),
                synth_lines,
                option_lines,
            )

        commit_session(
            at,
            LAST_READINGS,
            MasterBook(),
            OptionBuyBook(),
            synth_lines,
            option_lines,
        )

        syn = MasterBook()
        ob = OptionBuyBook()
        print("\n=== Ledgers ===")
        print(
            f"Synthetic: capital ₹{syn.capital:,.0f} | realised ₹{syn.realised_pnl:,.0f} "
            f"| open={syn.is_open} | closed={len(syn.closed)}"
        )
        print(
            f"Option-buy: capital ₹{ob.capital:,.0f} | realised ₹{ob.realised_pnl:,.0f} "
            f"| open={ob.is_open} | closed={len(ob.closed)}"
        )
    finally:
        market.close()


if __name__ == "__main__":
    main()
