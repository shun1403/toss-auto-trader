import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from test_intraday import D1, RATE, RISK, day_bars  # noqa: E402

from toss_trader.kr_momentum import run_momentum, signals, write_kr_momentum_report  # noqa: E402

# 분 인덱스: 0 = 09:00, 29 = 09:29, 350 = 14:50, 379 = 15:19
UP_MORNING = {29: (25_000, 25_200, 25_000, 25_200)}  # 전날 종가 25,000 → 09:29 종가 25,200 (+0.8%)
LATE_RISE = {350: (25_000, 25_010, 24_990, 25_000), 379: (25_100, 25_160, 25_100, 25_150)}  # 마지막 30분 +0.6%


def two_days(today_path):
    d0, d1 = D1, D1 + timedelta(days=1)
    return {d0: day_bars(d0, {}), d1: day_bars(d1, today_path)}


def test_signal_and_last_half_hour_returns():
    days = two_days({**UP_MORNING, **LATE_RISE})
    [(d, (r1, r2))] = signals(days).items()
    assert d == D1 + timedelta(days=1)
    assert round(r1, 4) == 0.008 and round(r2, 4) == 0.006


def test_trades_only_after_up_morning():
    up = run_momentum(two_days({**UP_MORNING, **LATE_RISE}), RISK, commission_rate=RATE)
    [t] = up.round_trips
    assert (t.entry_price, t.exit_price, t.exit_reason) == (25_005, 25_145, "LAST_HALF_HOUR") and t.pnl > 0
    down = {29: (25_000, 25_000, 24_800, 24_800), **LATE_RISE}
    assert run_momentum(two_days(down), RISK, commission_rate=RATE).round_trips == []
    assert len(run_momentum(two_days(down), RISK, commission_rate=RATE, always=True).round_trips) == 1  # 기준선


def test_no_lookahead_signal_uses_only_morning():
    a = signals(two_days({**UP_MORNING, **LATE_RISE}))
    b = signals(two_days({**UP_MORNING, 379: (20_000, 20_000, 20_000, 20_000)}))  # 오후가 달라도
    assert list(a.values())[0][0] == list(b.values())[0][0]  # 신호(첫 30분)는 같다


def test_report(tmp_path):
    days, d = {}, D1
    for i in range(40):
        while d.weekday() >= 5:
            d += timedelta(days=1)
        days[d] = day_bars(d, {**UP_MORNING, **LATE_RISE} if i % 2 else {})
        d += timedelta(days=1)
    bars = [b for v in days.values() for b in v]
    text = write_kr_momentum_report({"496080": bars}, RISK, tmp_path, commission_rate=RATE).read_text(encoding="utf-8")
    for s in ("## 496080", "장중 모멘텀 (09:30 상승일만)", "기준선", "신호 진단", "## 결론"):
        assert s in text, s
