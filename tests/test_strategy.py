from datetime import datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from test_evidence import CFG, held, inputs  # noqa: E402

from toss_trader.evidence import decide  # noqa: E402
from toss_trader.strategy import Signal, StopLossMonitor, make_signal  # noqa: E402

KST = ZoneInfo("Asia/Seoul")


def test_buy_dossier_makes_buy_signal():
    s = make_signal(decide(inputs(), CFG), dossier_id=11)
    assert s == Signal(symbol="496080", action="BUY", qty=3, limit_price=26_105, dossier_id=11, reason="")


def test_hold_makes_no_signal():
    assert make_signal(decide(held(), CFG), dossier_id=1) is None


def test_sell_dossier_makes_sell_signal_with_reason():
    from test_evidence import Quote, NOW

    d = decide(held(quote=Quote("496080", 24_000, NOW, "ws", False), best_bid=24_000), CFG)
    s = make_signal(d, dossier_id=2)
    assert s.action == "SELL" and s.qty == 3 and "STOP_LOSS" in s.reason


def monitor():
    return StopLossMonitor(stop_loss_pct=Decimal("3"), window=(time(9, 10), time(15, 15)))


def at(h, m):
    return datetime(2026, 11, 3, h, m, tzinfo=KST)


def test_intraday_stop_loss_fires_once():
    mon = monitor()
    assert mon.on_price("496080", 24_800, at(10, 0), qty=3, avg_cost=Decimal("25500"), best_bid=24_795) is None
    s = mon.on_price("496080", 24_735, at(10, 1), qty=3, avg_cost=Decimal("25500"), best_bid=24_730)
    assert s.action == "SELL" and s.qty == 3 and s.limit_price == 24_730 and s.reason == "STOP_LOSS_INTRADAY"
    assert mon.on_price("496080", 24_700, at(10, 2), qty=3, avg_cost=Decimal("25500"), best_bid=24_695) is None


def test_intraday_stop_loss_respects_window_and_position():
    mon = monitor()
    assert mon.on_price("496080", 20_000, at(9, 5), qty=3, avg_cost=Decimal("25500"), best_bid=20_000) is None
    assert mon.on_price("496080", 20_000, at(15, 16), qty=3, avg_cost=Decimal("25500"), best_bid=20_000) is None
    assert mon.on_price("496080", 20_000, at(10, 0), qty=0, avg_cost=None, best_bid=20_000) is None


def test_intraday_stop_loss_rearms_next_day():
    mon = monitor()
    assert mon.on_price("496080", 24_000, at(10, 0), qty=3, avg_cost=Decimal("25500"), best_bid=24_000)
    nxt = datetime(2026, 11, 4, 10, 0, tzinfo=KST)
    assert mon.on_price("496080", 24_000, nxt, qty=3, avg_cost=Decimal("25500"), best_bid=24_000)
