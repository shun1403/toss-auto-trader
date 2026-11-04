"""단기 매매 후보 비교(`scripts/backtest.py --short-term`). 숫자는 미리 고정하고(튜닝 없음) 개발·검증 두 구간에서
모두 수익이 나는 것만 '통과'로 본다. 실제 트레이더는 바꾸지 않는다.

1분봉(장중, 다음 날로 넘기지 않음, 15:10 청산, 하루 최대 2번, 14:30 이후 신규 없음)
- ORB 추세일: 시가 범위(30분) 돌파 매수 → +1% 또는 범위 최저가 이탈. 전날 종가 > 20일 평균인 날만
- ORB 5분: 시가 범위 5분 돌파(Concretum 'Can Day Trading Really Be Profitable'의 매수 쪽) → 범위 최저가 이탈·15:10
- 평균가 회귀: 10:00 이후 종가가 당일 평균가(1분봉 가격 평균)보다 0.5% 낮으면 매수 → 평균가 회복 또는 −1% 손절
- 변동성 돌파(당일): 당일 시가 + 0.5 × 전날 변동폭을 넘으면 매수 → 15:10 청산
- 시가 매수 → 종가 매도: 장중에 오르는 힘이 있는지 보는 기준선
일봉(2015~, 다음 날 시가에 판다)
- 변동성 돌파(래리 윌리엄스 원형, k=0.5): 목표가를 넘으면 매수 → 다음 날 시가 매도
- 오버나이트: 종가 매수 → 다음 날 시가 매도
체결: 매수 = 가격 + 1틱, 매도 = 가격 − 1틱(목표가 지정가 매도는 목표가), 실제 수수료 계산식, 정수 주.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from toss_trader.backtest import Bar, BacktestResult, RoundTrip, split_periods
from toss_trader.config import RiskConfig
from toss_trader.intraday import MinuteBar, by_day, hold_over
from toss_trader.money import estimate_commission, round_to_tick, tick_size

KST = ZoneInfo("Asia/Seoul")
FLAT_BY = time(15, 10)
LAST_ENTRY = time(14, 30)
MAX_TRADES = 2


def _up(px: float | int) -> int:
    p = round_to_tick(int(px), is_etf=True, direction="up")
    return p + tick_size(p, is_etf=True)


def _down(px: int) -> int:
    return px - tick_size(px, is_etf=True)


class _Book:
    """현금·보유·체결 기록. 매수 예산 = 현금 − 예비금."""

    def __init__(self, risk: RiskConfig, rate: Decimal):
        self.risk, self.rate = risk, rate
        self.res = BacktestResult(initial=risk.initial_capital_krw)
        self.cash, self.qty, self.entry = risk.initial_capital_krw, 0, None

    def buy(self, d: date, px: int) -> bool:
        budget = max(self.cash - self.risk.cash_reserve_krw, 0)
        n = budget // px
        while n > 0 and n * px + estimate_commission(n * px, self.rate) > budget:
            n -= 1
        if n <= 0:
            return False
        fee = estimate_commission(n * px, self.rate)
        self.cash -= n * px + fee
        self.res.total_costs += fee
        self.qty, self.entry = n, {"date": d, "price": px, "fee": fee, "cost": n * px}
        return True

    def sell(self, d: date, px: int, reason: str) -> None:
        proceeds = self.qty * px
        fee = estimate_commission(proceeds, self.rate)
        self.cash += proceeds - fee
        self.res.total_costs += fee
        costs = self.entry["fee"] + fee
        self.res.round_trips.append(RoundTrip(self.entry["date"], d, self.qty, self.entry["price"], px, costs,
                                              proceeds - self.entry["cost"] - costs, reason))
        self.qty, self.entry = 0, None


# ---------------------------------------------------------------- 1분봉 규칙

@dataclass
class DayState:
    bars: list[MinuteBar]
    prev: list[tuple[int, int, int, int]]  # 이전 거래일들 (시가, 고가, 저가, 종가), 오래된 순
    data: dict[str, Any]


@dataclass(frozen=True)
class IntradayRule:
    key: str
    label: str
    prepare: Callable[[DayState], bool]  # False면 그날은 쉼
    entry: Callable[[int, MinuteBar, DayState], int | None]  # 매수 가격(틱 정렬 전) 또는 None
    exit: Callable[[int, MinuteBar, DayState, int], tuple[int, str] | None]  # (매도 가격, 이유)


def _mins(t: time) -> int:
    return t.hour * 60 + t.minute


def _orb(range_min: int, take_profit: float | None, trend_only: bool) -> tuple[Callable, Callable, Callable]:
    def prepare(s: DayState) -> bool:
        if trend_only:
            closes = [c for *_, c in s.prev[-20:]]
            if len(closes) < 20 or s.prev[-1][3] <= sum(closes) / 20:
                return False
        rng = [b for b in s.bars if _mins(b.at.time()) < 540 + range_min]
        if len(rng) < range_min * 0.8:
            return False
        s.data.update(hi=max(b.high for b in rng), lo=min(b.low for b in rng), start=540 + range_min)
        return True

    def entry(i: int, b: MinuteBar, s: DayState) -> int | None:
        return b.close if _mins(b.at.time()) >= s.data["start"] and b.close > s.data["hi"] else None

    def exit_(i: int, b: MinuteBar, s: DayState, px: int) -> tuple[int, str] | None:
        stop = round_to_tick(s.data["lo"], is_etf=True, direction="down")
        if b.low < stop:
            return _down(min(b.open, stop)), "STOP_RANGE_LOW"
        if take_profit is not None:
            target = round_to_tick(int(px * (1 + take_profit / 100)), is_etf=True, direction="up")
            if b.high >= target:
                return target, "TAKE_PROFIT"
        return None

    return prepare, entry, exit_


def _avg_revert() -> tuple[Callable, Callable, Callable]:
    def prepare(s: DayState) -> bool:
        s.data.update(sum=0.0, n=0)
        return True

    def avg(i: int, s: DayState) -> float:
        while s.data["n"] <= i:  # i번째 봉까지의 평균(그 봉 포함, 미래 없음)
            b = s.bars[s.data["n"]]
            s.data["sum"] += (b.high + b.low + b.close) / 3
            s.data["n"] += 1
        return s.data["sum"] / s.data["n"]

    def entry(i: int, b: MinuteBar, s: DayState) -> int | None:
        a = avg(i, s)
        return b.close if b.at.time() >= time(10, 0) and b.close < a * 0.995 else None

    def exit_(i: int, b: MinuteBar, s: DayState, px: int) -> tuple[int, str] | None:
        a = avg(i, s)
        stop = round_to_tick(int(px * 0.99), is_etf=True, direction="down")
        if b.low < stop:
            return _down(min(b.open, stop)), "STOP_1PCT"
        target = round_to_tick(int(a), is_etf=True, direction="up")
        if b.high >= target > px:
            return target, "BACK_TO_AVERAGE"
        return None

    return prepare, entry, exit_


def _vb_intraday(k: float) -> tuple[Callable, Callable, Callable]:
    def prepare(s: DayState) -> bool:
        if not s.prev or not s.bars:
            return False
        _, ph, pl, _ = s.prev[-1]
        s.data["target"] = s.bars[0].open + k * (ph - pl)
        s.data["done"] = False
        return True

    def entry(i: int, b: MinuteBar, s: DayState) -> int | None:
        if s.data["done"] or b.high < s.data["target"]:
            return None
        s.data["done"] = True  # 하루 한 번
        return int(max(b.open, s.data["target"]))

    return prepare, entry, lambda i, b, s, px: None


def _open_to_close() -> tuple[Callable, Callable, Callable]:
    def prepare(s: DayState) -> bool:
        s.data["done"] = False
        return True

    def entry(i: int, b: MinuteBar, s: DayState) -> int | None:
        if s.data["done"] or b.at.time() < time(9, 5):
            return None
        s.data["done"] = True
        return b.close

    return prepare, entry, lambda i, b, s, px: None


INTRADAY_RULES: list[IntradayRule] = [
    IntradayRule("orb_trend", "시가 범위 돌파 (상승 추세일만)", *_orb(30, 1.0, trend_only=True)),
    IntradayRule("orb5", "시가 범위 5분 돌파", *_orb(5, None, trend_only=False)),
    IntradayRule("avg_revert", "장중 평균가 회귀", *_avg_revert()),
    IntradayRule("vb_intraday", "변동성 돌파 (당일 청산)", *_vb_intraday(0.5)),
    IntradayRule("open_close", "시가 매수 → 종가 매도 (기준선)", *_open_to_close()),
]


def daily_ohlc(days: dict[date, list[MinuteBar]]) -> dict[date, tuple[int, int, int, int]]:
    return {d: (b[0].open, max(x.high for x in b), min(x.low for x in b), b[-1].close) for d, b in days.items() if b}


def run_intraday(days: dict[date, list[MinuteBar]], rule: IntradayRule, risk: RiskConfig, *,
                 commission_rate: Decimal, start: date | None = None, end: date | None = None) -> BacktestResult:
    book = _Book(risk, commission_rate)
    ohlc = daily_ohlc(days)
    order = sorted(days)
    for k, d in enumerate(order):
        if (start and d < start) or (end and d > end):
            continue
        s = DayState(days[d], [ohlc[x] for x in order[:k]], {})
        trades = 0
        if s.bars and rule.prepare(s):
            for i, b in enumerate(s.bars):
                t = b.at.time()
                if book.qty:
                    hit = rule.exit(i, b, s, book.entry["price"])
                    if hit is None and t >= FLAT_BY:
                        hit = (_down(b.close), "FLAT_BY_CLOSE")
                    if hit:
                        book.sell(d, hit[0], hit[1])
                        continue
                if not book.qty and trades < MAX_TRADES and t < LAST_ENTRY:
                    want = rule.entry(i, b, s)
                    if want is not None and book.buy(d, _up(want)):
                        trades += 1
            if book.qty:  # 15:10 봉이 없던 날
                book.sell(d, _down(s.bars[-1].close), "FLAT_LAST_BAR")
        if any(rt.exit_date == d for rt in book.res.round_trips):
            book.res.days_in_market += 1
        book.res.equity_curve.append((d, book.cash))
    return book.res


# ---------------------------------------------------------------- 일봉 규칙 (다음 날 시가 매도)

def run_next_open(bars: list[Bar], entry: Callable[[int], int | None], risk: RiskConfig, *, commission_rate: Decimal,
                  start: date, end: date) -> BacktestResult:
    """i일에 entry(i)가 가격을 주면 그 가격(+1틱)에 사서 i+1일 시가(−1틱)에 판다."""
    book = _Book(risk, commission_rate)
    for i, b in enumerate(bars):
        if b.date < start or b.date > end:
            continue
        if book.qty:
            book.sell(b.date, _down(int(b.open)), "NEXT_OPEN")
        px = entry(i)
        if px is not None and i + 1 < len(bars) and bars[i + 1].date <= end:
            book.buy(b.date, _up(px))
        if book.qty:
            book.res.days_in_market += 1
        book.res.equity_curve.append((b.date, book.cash + book.qty * int(b.close)))
    return book.res


def vb_next_open(bars: list[Bar], k: float = 0.5) -> Callable[[int], int | None]:
    def entry(i: int) -> int | None:
        if i == 0:
            return None
        p, b = bars[i - 1], bars[i]
        target = float(b.open) + k * float(p.high - p.low)
        return int(max(float(b.open), target)) if float(b.high) >= target else None

    return entry


def overnight(bars: list[Bar]) -> Callable[[int], int | None]:
    return lambda i: int(bars[i].close)


# ---------------------------------------------------------------- 보고서

def _cell(res: BacktestResult) -> str:
    m = res.metrics()
    wr = f"{m['win_rate'] * 100:.0f}%" if m["win_rate"] is not None else "-"
    return f"{m['return_pct']:+.1f}% / {m['max_drawdown_pct']:.1f}% / {len(res.round_trips)}회 / 승률 {wr}"


def _passes(dev: BacktestResult, val: BacktestResult) -> bool:
    return dev.metrics()["return_pct"] > 0 and val.metrics()["return_pct"] > 0 and len(dev.round_trips) >= 20


def write_short_term_report(
    minute_bars: list[MinuteBar], daily_bars: list[Bar], risk: RiskConfig, reports_dir: Path, *,
    commission_rate: Decimal, symbol: str, daily_start: date | None = None,
) -> Path:
    kw = dict(commission_rate=commission_rate)
    days = by_day(minute_bars)
    md = sorted(days)
    mdev, mval = split_periods(md)
    head = "| 방식 | 개발 구간 (수익률 / 최대 낙폭 / 거래 / 승률) | 검증 구간 | 통과 |\n|---|---|---|---|"
    lines = [
        f"# 단기 매매 후보 비교 — {symbol}",
        "",
        f"- 생성: {datetime.now(KST).isoformat(timespec='seconds')}",
        f"- 초기금 {risk.initial_capital_krw:,}원 · 예비금 {risk.cash_reserve_krw:,}원 · 수수료율 {commission_rate}",
        "- 숫자는 미리 고정(튜닝 없음). **개발·검증 두 구간 모두 수익 + 개발 구간 거래 20회 이상**이면 통과",
        "- 체결: 매수 가격 + 1틱, 매도 가격 − 1틱(목표가 지정가 매도는 목표가). 실제보다 유리하게 나오기 쉽다",
        "",
        f"## 장중 (1분봉 {len(md)}거래일: 개발 {mdev[0]} ~ {mdev[-1]} / 검증 {mval[0]} ~ {mval[-1]})",
        "",
        "15:10 청산(다음 날로 안 넘김), 하루 최대 2번, 14:30 이후 신규 매수 없음",
        "",
        head,
    ]
    passed: list[str] = []
    for rule in INTRADAY_RULES:
        dv = run_intraday(days, rule, risk, start=mdev[0], end=mdev[-1], **kw)
        vl = run_intraday(days, rule, risk, start=mval[0], end=mval[-1], **kw)
        ok = _passes(dv, vl)
        passed += [rule.label] if ok else []
        lines.append(f"| {rule.label} | {_cell(dv)} | {_cell(vl)} | {'✅' if ok else '✕'} |")
    lines.append(f"| 참고: 그냥 보유 | {hold_over(days, risk, start=mdev[0], end=mdev[-1], **kw)['return_pct']:+.1f}% "
                 f"| {hold_over(days, risk, start=mval[0], end=mval[-1], **kw)['return_pct']:+.1f}% | |")

    dbars = [b for b in daily_bars if daily_start is None or b.date >= daily_start]
    if len(dbars) > 100:
        ddays = [b.date for b in dbars]
        ddev, dval = split_periods(ddays)
        lines += ["", f"## 하루씩 사고팔기 (일봉 {len(ddays)}거래일: 개발 {ddev[0]} ~ {ddev[-1]} / 검증 {dval[0]} ~ {dval[-1]})",
                  "", "다음 날 시가에 판다(매일 한 번 사고팖)", "", head]
        for label, fn in (("변동성 돌파 k=0.5 (래리 윌리엄스)", vb_next_open(daily_bars)),
                          ("오버나이트 (종가 매수 → 다음 날 시가 매도)", overnight(daily_bars))):
            dv = run_next_open(daily_bars, fn, risk, start=ddev[0], end=ddev[-1], **kw)
            vl = run_next_open(daily_bars, fn, risk, start=dval[0], end=dval[-1], **kw)
            ok = _passes(dv, vl)
            passed += [label] if ok else []
            lines.append(f"| {label} | {_cell(dv)} | {_cell(vl)} | {'✅' if ok else '✕'} |")

        def bh(a: date, b: date) -> str:
            seg = [x for x in daily_bars if a <= x.date <= b]
            return f"{(float(seg[-1].close) / float(seg[0].close) - 1) * 100:+.1f}%"

        lines.append(f"| 참고: 그냥 보유 | {bh(ddev[0], ddev[-1])} | {bh(dval[0], dval[-1])} | |")

    lines += ["", "## 결론", ""]
    if passed:
        lines.append(f"- 통과: **{', '.join(passed)}**. 실제 트레이더에 넣기 전 페이퍼 운영으로 한 번 더 확인한다.")
    else:
        lines.append("- **통과한 단기 매매 규칙이 없다.** 이 종목에서는 자주 사고팔수록 불리했다.")
    lines += [
        "- 통과해도 '그냥 보유'보다 수익이 낮으면 단기 매매를 할 이유가 약하다(세금·시간·체결 위험).",
        "- 이 비교를 보고 숫자를 바꿔 다시 돌리면 과거에만 맞춘 규칙을 고르게 된다.",
        "",
    ]
    out = Path(reports_dir) / "backtest"
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"short-term-{symbol}-{datetime.now(KST):%Y%m%d-%H%M}.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path
