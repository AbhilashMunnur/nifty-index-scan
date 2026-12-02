"""Paper ledgers for the two morning books. Live orders are never placed."""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

from src.intraday_pro import (
    BUY_BOOK,
    BUY_EXIT,
    BUY_NAME,
    ENTRY_CLOCK,
    FIRST_DAY,
    RATIO_BOOK,
    RATIO_EXIT,
    RATIO_NAME,
    STARTING_CAPITAL,
    allowed,
    long_short,
    size_three_to_one,
)
from src.loka_kalyanam import leg_costs
from src.option_buy_strategy import size_from_premium


def _money(value: float) -> float:
    return round(float(value) + 1e-9, 2)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class _Book:
    name = ""
    exit_clock = ""

    def __init__(self, path: Path):
        self.path = path
        self.started_on = FIRST_DAY.isoformat()
        self.starting_capital = STARTING_CAPITAL
        self.capital = STARTING_CAPITAL
        self.realised_pnl = 0.0
        self.position: dict | None = None
        self.closed: list[dict] = []
        self.updated_at = ""
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.name = str(raw.get("name") or self.name)
        self.started_on = str(raw.get("started_on") or self.started_on)
        self.starting_capital = float(raw.get("starting_capital") or STARTING_CAPITAL)
        self.capital = float(raw.get("capital") or self.starting_capital)
        self.realised_pnl = float(raw.get("realised_pnl") or 0)
        self.position = raw.get("position")
        self.closed = list(raw.get("closed") or [])
        self.updated_at = str(raw.get("updated_at") or "")
        self._load_extra(raw)

    def _load_extra(self, raw: dict) -> None:
        return None

    def _payload(self) -> dict:
        return {
            "name": self.name,
            "started_on": self.started_on,
            "starting_capital": self.starting_capital,
            "capital": _money(self.capital),
            "realised_pnl": _money(self.realised_pnl),
            "updated_at": self.updated_at,
            "position": self.position,
            "closed": self.closed,
        }

    def save(self) -> None:
        self.updated_at = _now()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self._payload(), indent=2) + "\n", encoding="utf-8")

    @property
    def is_open(self) -> bool:
        return isinstance(self.position, dict)

    def entered_on(self, day: date) -> bool:
        iso = day.isoformat()
        if self.is_open and self.position.get("entry_date") == iso:
            return True
        return any(trade.get("entry_date") == iso for trade in self.closed)


class IntradayBuyBook(_Book):
    name = BUY_NAME
    exit_clock = BUY_EXIT

    def __init__(self, path: Path | None = None):
        super().__init__(path or BUY_BOOK)

    def enter(
        self,
        *,
        script: str,
        side: str,
        day: date,
        spot: float,
        pcr: float,
        pcr_rank: float,
        symbol: str,
        token: str,
        raw_open: float,
        strike: int,
        expiry: str,
        lot_size: int,
        entry_clock: str = ENTRY_CLOCK,
    ) -> str:
        if not allowed(day):
            return f"{self.name}: paper starts {FIRST_DAY.isoformat()}. No entry on {day.isoformat()}."
        if self.is_open or self.entered_on(day):
            return f"{self.name}: already traded on {day.isoformat()}."
        opt = "CE" if side == "Buy" else "PE"
        sized = size_from_premium(raw_open, lot_size, script, STARTING_CAPITAL)
        if not sized:
            return f"{self.name}: cannot size {script} {opt} (raw={raw_open:.2f}, lot={lot_size})."
        self.position = {
            "script": script,
            "tier": "base",
            "side": side,
            "signal_side": side,
            "opt_side": opt,
            "action": "Buy",
            "entry_date": day.isoformat(),
            "entry_clock": entry_clock,
            "exit_clock": self.exit_clock,
            "spot_entry": round(float(spot), 2),
            "pcr": round(float(pcr), 4),
            "pcr_rank": round(float(pcr_rank), 4),
            "symbol": symbol,
            "token": token,
            "raw_open": round(float(raw_open), 2),
            "entry": sized["entry"],
            "slip": sized["slip"],
            "strike": int(strike),
            "expiry": expiry,
            "lots": sized["lots"],
            "lot_size": int(lot_size),
            "qty": sized["qty"],
            "premium_budget": _money(STARTING_CAPITAL),
            "capital_before": _money(self.capital),
        }
        self.save()
        return (
            f"{self.name}: BASE Buy {opt} {script} {sized['lots']} lots @ {strike} "
            f"fill {sized['entry']:.2f} | rank {pcr_rank:.2%} | paper only"
        )

    def exit(self, *, day: date, raw_open: float, clock: str = BUY_EXIT, why: str = "time") -> str:
        pos = self.position
        if not pos:
            return f"{self.name}: nothing open."
        slip = float(pos["slip"])
        exit_px = round(max(0.05, float(raw_open) - slip), 2)
        qty = int(pos["qty"])
        entry = float(pos["entry"])
        points = exit_px - entry
        gross = points * qty
        costs = leg_costs(day, exit_px, entry, qty)
        net = gross - float(costs["total"])
        self.capital = _money(self.capital + net)
        self.realised_pnl = _money(self.realised_pnl + net)
        trade = {
            **pos,
            "exit_date": day.isoformat(),
            "exit_clock": clock,
            "exit_why": why,
            "exit_raw": round(float(raw_open), 2),
            "exit": exit_px,
            "points": round(points, 2),
            "gross": _money(gross),
            "charges": costs["total"],
            "net": _money(net),
            "capital_after": _money(self.capital),
        }
        self.closed.append(trade)
        self.position = None
        self.save()
        return (
            f"{self.name}: EXIT Buy {trade['opt_side']} {trade['script']} "
            f"{points:+.2f} pts net ₹{trade['net']:,.0f} ({why}) | paper only"
        )


class IntradayRatioBook(_Book):
    name = RATIO_NAME
    exit_clock = RATIO_EXIT

    def __init__(self, path: Path | None = None):
        self.capital_year = FIRST_DAY.year
        super().__init__(path or RATIO_BOOK)

    def _load_extra(self, raw: dict) -> None:
        self.capital_year = int(raw.get("capital_year") or FIRST_DAY.year)

    def _payload(self) -> dict:
        body = super()._payload()
        body["capital_year"] = self.capital_year
        return body

    def _stake(self, day: date) -> float:
        if self.capital_year != day.year:
            self.capital = STARTING_CAPITAL
            self.capital_year = day.year
        return self.capital

    def enter(
        self,
        *,
        script: str,
        side: str,
        day: date,
        spot: float,
        pcr: float,
        pcr_rank: float,
        strike: int,
        expiry: str,
        lot_size: int,
        call_strike: int | None = None,
        put_strike: int | None = None,
        long_symbol: str,
        long_token: str,
        long_raw: float,
        short_symbol: str,
        short_token: str,
        short_raw: float,
        entry_clock: str = ENTRY_CLOCK,
    ) -> str:
        if not allowed(day):
            return f"{self.name}: paper starts {FIRST_DAY.isoformat()}. No entry on {day.isoformat()}."
        if self.is_open or self.entered_on(day):
            return f"{self.name}: already traded on {day.isoformat()}."
        long_opt, short_opt = long_short(side)
        stake = self._stake(day)
        sized = size_three_to_one(stake, long_raw, short_raw, spot, lot_size, script)
        if not sized:
            return f"{self.name}: cannot size {script} 3:1 (long={long_raw:.2f}, short={short_raw:.2f})."
        self.position = {
            "script": script,
            "tier": "base",
            "side": side,
            "entry_date": day.isoformat(),
            "entry_clock": entry_clock,
            "exit_clock": self.exit_clock,
            "spot_entry": round(float(spot), 2),
            "pcr": round(float(pcr), 4),
            "pcr_rank": round(float(pcr_rank), 4),
            "strike": int(strike),
            "call_strike": int(call_strike if call_strike is not None else strike),
            "put_strike": int(put_strike if put_strike is not None else strike),
            "expiry": expiry,
            "lot_size": int(lot_size),
            "long_opt": long_opt,
            "short_opt": short_opt,
            "long_symbol": long_symbol,
            "long_token": long_token,
            "short_symbol": short_symbol,
            "short_token": short_token,
            "long_raw": round(float(long_raw), 2),
            "short_raw": round(float(short_raw), 2),
            "long_entry": sized["long_entry"],
            "short_entry": sized["short_entry"],
            "slip_long": sized["slip_long"],
            "slip_short": sized["slip_short"],
            "long_lots": sized["buy_lots"],
            "short_lots": sized["sell_lots"],
            "k": sized["k"],
            "capital_used": sized["capital_used"],
            "capital_before": _money(stake),
        }
        self.save()
        return (
            f"{self.name}: BASE {side} {script} {sized['buy_lots']} long {long_opt} / "
            f"{sized['sell_lots']} short {short_opt} "
            f"CE {int(call_strike if call_strike is not None else strike)} / "
            f"PE {int(put_strike if put_strike is not None else strike)} "
            f"| rank {pcr_rank:.2%} | paper only"
        )

    def exit(
        self,
        *,
        day: date,
        long_raw: float,
        short_raw: float,
        clock: str = RATIO_EXIT,
        why: str = "time",
    ) -> str:
        pos = self.position
        if not pos:
            return f"{self.name}: nothing open."
        lot = int(pos["lot_size"])
        long_exit = round(max(0.05, float(long_raw) - float(pos["slip_long"])), 2)
        short_exit = round(float(short_raw) + float(pos["slip_short"]), 2)
        long_qty = int(pos["long_lots"]) * lot
        short_qty = int(pos["short_lots"]) * lot
        long_pts = round(long_exit - float(pos["long_entry"]), 2)
        short_pts = round(float(pos["short_entry"]) - short_exit, 2)
        gross = long_pts * long_qty + short_pts * short_qty
        long_costs = leg_costs(day, long_exit, float(pos["long_entry"]), long_qty)
        short_costs = leg_costs(day, float(pos["short_entry"]), short_exit, short_qty)
        charges = float(long_costs["total"]) + float(short_costs["total"])
        net = gross - charges
        self.capital = _money(self.capital + net)
        self.realised_pnl = _money(self.realised_pnl + net)
        trade = {
            **pos,
            "exit_date": day.isoformat(),
            "exit_clock": clock,
            "exit_why": why,
            "long_exit": long_exit,
            "short_exit": short_exit,
            "long_points": long_pts,
            "short_points": short_pts,
            "gross": _money(gross),
            "charges": _money(charges),
            "net": _money(net),
            "capital_after": _money(self.capital),
        }
        self.closed.append(trade)
        self.position = None
        self.save()
        return (
            f"{self.name}: EXIT {trade['side']} {trade['script']} "
            f"net ₹{trade['net']:,.0f} ({why}) | paper only"
        )
