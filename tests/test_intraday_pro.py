import json
from datetime import date, datetime, time
from pathlib import Path

from src.desk import _pair_strike, build_desk
from src.intraday_pro import FIRST_DAY, exit_due, record_morning, size_three_to_one
from src.master_strategy import hedge_strikes
from src.intraday_pro_book import IntradayBuyBook, IntradayRatioBook
from src.option_buy_strategy import STARTING_CAPITAL, size_from_premium


def test_short_is_two_strikes_in_the_money_and_the_long_stays_at_the_money():
    assert hedge_strikes(26000, 50, "Buy") == (26000, 26100)
    assert hedge_strikes(26000, 50, "Sell") == (25900, 26000)
    assert hedge_strikes(64000, 100, "Buy") == (64000, 64200)
    assert _pair_strike({"strike": 26000, "call_strike": 26000, "put_strike": 26100}) == "CE 26000 / PE 26100"
    assert _pair_strike({"strike": 26000}) == 26000


def test_three_long_for_each_short_and_stake_fits():
    sized = size_three_to_one(10_000_000, 100.0, 80.0, 26000.0, 65, "NIFTY")
    assert sized is not None
    assert sized["buy_lots"] == 3 * sized["sell_lots"]
    assert sized["capital_used"] <= 10_000_000
    assert sized["long_entry"] > 100
    assert sized["short_entry"] < 80


def test_buy_sizes_from_one_crore_and_refuses_the_day_before_the_start(tmp_path: Path):
    book = IntradayBuyBook(tmp_path / "buy.json")
    book.capital = 50_000_000
    early = book.enter(
        script="NIFTY", side="Buy", day=date(2026, 12, 2), spot=26000, pcr=1, pcr_rank=0.05,
        symbol="NIFTYCE", token="1", raw_open=100, strike=26000, expiry="2026-12-08", lot_size=65,
    )
    assert "No entry" in early
    assert book.position is None
    message = book.enter(
        script="NIFTY", side="Sell", day=FIRST_DAY, spot=26000, pcr=1, pcr_rank=0.95,
        symbol="NIFTYPE", token="2", raw_open=100, strike=26000, expiry="2026-12-08", lot_size=65,
    )
    assert book.is_open
    assert book.position["opt_side"] == "PE"
    assert book.position["lots"] == size_from_premium(100, 65, "NIFTY", STARTING_CAPITAL)["lots"]
    assert "BASE Buy PE" in message


def test_ratio_resets_to_one_crore_on_the_new_year_and_exits_the_same_day(tmp_path: Path):
    book = IntradayRatioBook(tmp_path / "ratio.json")
    book.capital = 50_000_000
    book.capital_year = 2025
    book.save()
    again = IntradayRatioBook(book.path)
    again.enter(
        script="NIFTY", side="Buy", day=date(2027, 1, 4), spot=26000, pcr=0.8, pcr_rank=0.05,
        strike=26000, expiry="2027-01-07", lot_size=65,
        long_symbol="CE", long_token="c", long_raw=40,
        short_symbol="PE", short_token="p", short_raw=30,
    )
    assert again.position["capital_before"] == 10_000_000
    assert again.position["long_lots"] == 3 * again.position["short_lots"]
    assert exit_due(again.position, datetime(2027, 1, 4, 15, 24), time(15, 25)) is False
    assert exit_due(again.position, datetime(2027, 1, 4, 15, 25), time(15, 25)) is True
    again.exit(day=date(2027, 1, 4), long_raw=50, short_raw=20, clock="15:25")
    assert again.position is None
    assert again.closed[-1]["long_points"] > 0
    assert again.capital_year == 2027


def test_morning_card_keeps_filler_out(tmp_path: Path):
    path = tmp_path / "decision.json"
    row = record_morning(
        FIRST_DAY,
        datetime(2026, 12, 3, 10, 5),
        [{"script": "BANKNIFTY", "spot": 1, "pcr": 0.8, "rank": 0.72, "tier": "filler", "side": "Sell", "expiry": "2026-12-29"}],
        buy_taken=False, buy_trade=None, buy_note="",
        ratio_taken=False, ratio_trade=None, ratio_note="",
        path=path,
    )
    assert "base rank only" in row["buy"]["summary"]
    assert row["ratio"]["taken"] is False


def test_desk_shows_both_morning_books(tmp_path: Path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "intraday_buy_pro_book.json").write_text(
        Path("data/intraday_buy_pro_book.json").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (data / "intraday_ratio_pro_book.json").write_text(
        Path("data/intraday_ratio_pro_book.json").read_text(encoding="utf-8"), encoding="utf-8"
    )
    desk = build_desk(tmp_path, date(2026, 12, 2))
    assert desk["intraday_buy"]["name"] == "Intraday Buy Pro"
    assert desk["intraday_buy"]["saved"] is True
    assert desk["intraday_buy"]["flat"] is True
    assert desk["intraday_buy"]["same_day"] is True
    assert desk["intraday_ratio"]["name"] == "Intraday Buy and Sell Pro"
    assert desk["intraday_ratio"]["flat"] is True
    closed = {
        "name": "Intraday Buy and Sell Pro",
        "started_on": "2026-12-03",
        "starting_capital": 10000000,
        "capital": 10100000,
        "realised_pnl": 100000,
        "updated_at": "2026-12-03 15:25:00",
        "position": None,
        "closed": [{
            "entry_date": "2026-12-03", "entry_clock": "10:05", "exit_date": "2026-12-03",
            "exit_clock": "15:25", "script": "NIFTY", "side": "Buy", "strike": 26000,
            "expiry": "2026-12-08", "long_opt": "CE", "short_opt": "PE",
            "long_symbol": "CE", "short_symbol": "PE", "long_entry": 100, "short_entry": 80,
            "long_exit": 120, "short_exit": 70, "long_lots": 3, "short_lots": 1,
            "pcr": 0.7, "pcr_rank": 0.05, "long_points": 20, "short_points": 10,
            "net": 100000, "charges": 10, "exit_why": "time", "capital_before": 10000000,
            "capital_after": 10100000,
        }],
    }
    (data / "intraday_ratio_pro_book.json").write_text(json.dumps(closed), encoding="utf-8")
    shown = build_desk(tmp_path, date(2026, 12, 3))["intraday_ratio"]["rows"]
    assert shown[0]["event"] == "Entry" and "exit_clock" not in shown[0]
    assert shown[1]["event"] == "Exit" and shown[1]["time"] == "15:25"
    assert "token" not in desk["intraday_buy"]["open"] if desk["intraday_buy"]["open"] else True
