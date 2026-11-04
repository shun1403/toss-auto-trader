"""단타(장중) 백테스트: 시가 범위 돌파(Opening Range Breakout). `scripts/backtest.py --intraday`로 실행한다.

규칙(널리 알려진 기본형)
- 장 시작 후 `range_minutes`분(기본 30분: 09:00~09:29)의 최고가·최저가가 그날의 시가 범위
- 범위가 끝난 뒤 1분봉 종가가 범위 최고가를 넘으면 매수(종가 + 1틱, 바로 체결될 지정가)
- 매도: 목표가(매수가 × (1 + take_profit_pct%)) 도달, 범위 최저가 이탈(손절), `flat_by`(15:10)에는 무조건 청산
  같은 봉에서 목표가와 손절 조건이 둘 다 나오면 손절로 본다(보수적). 손절은 범위 최저가 − 1틱(갭이면 시가 − 1틱)
- 하루 최대 `max_trades_per_day`번, `last_entry`(14:30) 이후 신규 매수 없음. 다음 날로 넘기지 않는다
- 예산·수수료·정수 주는 일봉 백테스트와 같다. 동시호가(15:20~) 봉은 쓰지 않는다
"""

from __future__ import annotations

import csv
import itertools
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from toss_trader.backtest import PASS_MAX_MDD_PCT, BacktestResult, RoundTrip, split_periods
from toss_trader.config import RiskConfig
from toss_trader.money import estimate_commission, round_to_tick, tick_size

KST = ZoneInfo("Asia/Seoul")
CLOSE_AUCTION = time(15, 20)


@dataclass(frozen=True)
class MinuteBar:
    at: datetime  # KST, 봉 시작 시각
    open: int
    high: int
    low: int
    close: int
    volume: int = 0  # 예전 파일(거래량 열 없음)은 0


@dataclass(frozen=True)
class OrbParams:
    range_minutes: int = 30
    take_profit_pct: Decimal = Decimal("1.0")
    max_trades_per_day: int = 2
    last_entry: time = time(14, 30)
    flat_by: time = time(15, 10)


def save_minutes_csv(path: Path, bars: list[MinuteBar]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["datetime", "open", "high", "low", "close", "volume"])
        for b in bars:
            w.writerow([b.at.isoformat(), b.open, b.high, b.low, b.close, b.volume])


def load_minutes_csv(path: Path) -> list[MinuteBar]:
    with path.open(encoding="utf-8") as f:
        return [MinuteBar(datetime.fromisoformat(r["datetime"]).astimezone(KST), int(Decimal(r["open"])),
                          int(Decimal(r["high"])), int(Decimal(r["low"])), int(Decimal(r["close"])),
                          int(Decimal(r.get("volume") or 0)))
                for r in csv.DictReader(f)]


def by_day(bars: list[MinuteBar]) -> dict[date, list[MinuteBar]]:
    out: dict[date, list[MinuteBar]] = {}
    for b in sorted(bars, key=lambda b: b.at):
        if b.at.time() < CLOSE_AUCTION:
            out.setdefault(b.at.date(), []).append(b)
    return out


def _minutes(t: time) -> int:
    return t.hour * 60 + t.minute


def run_orb(
    days: dict[date, list[MinuteBar]], p: OrbParams, risk: RiskConfig, *, commission_rate: Decimal,
    start: date | None = None, end: date | None = None, trade_days: set[date] | None = None,
) -> BacktestResult:
    """`trade_days`가 있으면 그 날에만 매매한다(예: 일봉 상승 추세인 날)."""
    res = BacktestResult(initial=risk.initial_capital_krw)
    cash = risk.initial_capital_krw
    range_end = 9 * 60 + p.range_minutes
    for d in sorted(days):
        if (start and d < start) or (end and d > end):
            continue
        bars = days[d]
        rng = [b for b in bars if _minutes(b.at.time()) < range_end]
        rest = [b for b in bars if _minutes(b.at.time()) >= range_end]
        skip = trade_days is not None and d not in trade_days
        if skip or len(rng) < p.range_minutes * 0.8 or not rest:  # 범위 봉이 모자라면(늦은 개장·데이터 누락) 그날은 쉼
            res.equity_curve.append((d, cash))
            continue
        hi, lo = max(b.high for b in rng), min(b.low for b in rng)
        qty, entry, trades = 0, None, 0
        for b in rest:
            t = b.at.time()
            if qty:
                stop = round_to_tick(lo, is_etf=True, direction="down")
                target = round_to_tick(int(entry["price"] * (1 + float(p.take_profit_pct) / 100)), is_etf=True,
                                       direction="up")
                px = reason = None
                if b.low < stop:  # 범위 최저가 '아래로' 내려가면(닿기만 하면 아님)
                    base = min(b.open, stop)
                    px, reason = base - tick_size(base, is_etf=True), "STOP_RANGE_LOW"
                elif b.high >= target:
                    px, reason = target, "TAKE_PROFIT"
                elif t >= p.flat_by:
                    px, reason = b.close - tick_size(b.close, is_etf=True), "FLAT_BY_CLOSE"
                if px is not None:
                    proceeds = qty * px
                    fee = estimate_commission(proceeds, commission_rate)
                    cash += proceeds - fee
                    res.total_costs += fee
                    costs = entry["fee"] + fee
                    res.round_trips.append(RoundTrip(d, d, qty, entry["price"], px, costs,
                                                     proceeds - entry["cost"] - costs, reason))
                    qty, entry = 0, None
                    continue
            if not qty and trades < p.max_trades_per_day and t < p.last_entry and b.close > hi:
                px = round_to_tick(b.close + tick_size(b.close, is_etf=True), is_etf=True, direction="up")
                budget = max(cash - risk.cash_reserve_krw, 0)
                n = budget // px
                while n > 0 and n * px + estimate_commission(n * px, commission_rate) > budget:
                    n -= 1
                if n > 0:
                    fee = estimate_commission(n * px, commission_rate)
                    cash -= n * px + fee
                    res.total_costs += fee
                    qty, entry, trades = n, {"price": px, "fee": fee, "cost": n * px}, trades + 1
        if qty and entry is not None:  # flat_by 봉이 없던 날(조기 폐장 등): 마지막 봉 종가로 청산
            last = rest[-1].close
            px = last - tick_size(last, is_etf=True)
            fee = estimate_commission(qty * px, commission_rate)
            cash += qty * px - fee
            res.total_costs += fee
            res.round_trips.append(RoundTrip(d, d, qty, entry["price"], px, entry["fee"] + fee,
                                             qty * px - entry["cost"] - entry["fee"] - fee, "FLAT_LAST_BAR"))
        if any(rt.exit_date == d for rt in res.round_trips):
            res.days_in_market += 1  # 거래한 날 수(단타의 '보유 기간' 대신)
        res.equity_curve.append((d, cash))
    return res


def hold_over(days: dict[date, list[MinuteBar]], risk: RiskConfig, *, commission_rate: Decimal,
              start: date, end: date) -> dict[str, float]:
    """같은 기간 첫날 시가에 사서 마지막 날 종가까지 보유(비교 기준)."""
    ds = [d for d in sorted(days) if start <= d <= end and days[d]]
    if not ds:
        return {"return_pct": 0.0}
    buy, sell = days[ds[0]][0].open, days[ds[-1]][-1].close
    n = max(risk.initial_capital_krw - risk.cash_reserve_krw, 0) // buy
    gain = n * (sell - buy) - estimate_commission(n * buy, commission_rate) - estimate_commission(n * sell, commission_rate)
    return {"return_pct": round(gain / risk.initial_capital_krw * 100, 2)}


DEFAULT_GRID: dict[str, list[Any]] = {
    "range_minutes": [15, 30],
    "take_profit_pct": [Decimal("0.5"), Decimal("1.0"), Decimal("1.5")],
}


def _row(label: str, res: BacktestResult, n_days: int) -> str:
    m = res.metrics()
    wr = f"{m['win_rate'] * 100:.0f}%" if m["win_rate"] is not None else "-"
    pf = m["profit_factor"] if m["profit_factor"] is not None else "-"
    per_day = len(res.round_trips) / n_days if n_days else 0
    return (f"| {label} | {m['return_pct']:+.2f}% | {m['max_drawdown_pct']:.2f}% | {len(res.round_trips)} | "
            f"{per_day:.2f} | {wr} | {pf} | {m['total_costs']:,}원 |")


_HEAD = ("| 설정 | 수익률 | 최대 낙폭 | 거래 | 하루 평균 | 승률 | 손익비(PF) | 수수료 |\n"
         "|---|---|---|---|---|---|---|---|")


def write_intraday_report(
    bars: list[MinuteBar], risk: RiskConfig, reports_dir: Path, *, commission_rate: Decimal, symbol: str,
    grid: dict[str, list[Any]] | None = None,
) -> Path:
    days = by_day(bars)
    all_days = sorted(days)
    if len(all_days) < 10:
        raise ValueError(f"분봉 데이터가 {len(all_days)}일뿐이라 백테스트하기 부족하다")
    dev, val = split_periods(all_days)
    grid = grid or DEFAULT_GRID
    keys = list(grid)
    combos = [OrbParams(**dict(zip(keys, c))) for c in itertools.product(*(grid[k] for k in keys))]
    kw = dict(commission_rate=commission_rate)
    dev_rows = sorted(
        ((p, run_orb(days, p, risk, start=dev[0], end=dev[-1], **kw)) for p in combos),
        key=lambda x: -x[1].metrics()["return_pct"],
    )
    best = dev_rows[0][0]
    default = OrbParams()

    def label(p: OrbParams) -> str:
        return f"범위 {p.range_minutes}분 · 목표 +{p.take_profit_pct}%"

    lines = [
        f"# 단타(시가 범위 돌파) 백테스트 — {symbol}",
        "",
        f"- 생성: {datetime.now(KST).isoformat(timespec='seconds')}",
        f"- 분봉 {len(bars):,}개 · {len(all_days)}거래일 ({all_days[0]} ~ {all_days[-1]})",
        f"- 초기금 {risk.initial_capital_krw:,}원 · 예비금 {risk.cash_reserve_krw:,}원 · 수수료율 {commission_rate}",
        "- 규칙: 장 시작 후 N분 최고가를 1분봉 종가가 넘으면 매수(종가+1틱) → 목표가 도달·범위 최저가 이탈·15:10 중 먼저 오는 것에 매도. "
        "하루 최대 2번, 14:30 이후 신규 매수 없음, 다음 날로 넘기지 않음",
        f"- 개발 구간 {dev[0]} ~ {dev[-1]} ({len(dev)}일) / 검증 구간 {val[0]} ~ {val[-1]} ({len(val)}일)",
    ]
    if len(all_days) < 120:
        lines.append(f"- **주의: {len(all_days)}거래일은 짧다.** 시장 국면 하나만 담겨 있을 수 있어 결과를 일반화하기 어렵다")
    lines += ["", "## 개발 구간: 설정별 비교", "", _HEAD]
    lines += [_row(label(p), r, len(dev)) for p, r in dev_rows]
    lines.append(f"| 참고: 그냥 보유 | {hold_over(days, risk, start=dev[0], end=dev[-1], **kw)['return_pct']:+.2f}% |||||||")
    lines += ["", "## 검증 구간", "", _HEAD]
    for name, p in ((f"개발 구간 1등 ({label(best)})", best), (f"기본값 ({label(default)})", default)):
        lines.append(_row(name, run_orb(days, p, risk, start=val[0], end=val[-1], **kw), len(val)))
    lines.append(f"| 참고: 그냥 보유 | {hold_over(days, risk, start=val[0], end=val[-1], **kw)['return_pct']:+.2f}% |||||||")
    full = run_orb(days, default, risk, **kw)
    reasons: dict[str, list[int]] = {}
    for t in full.round_trips:
        reasons.setdefault(t.exit_reason, []).append(t.pnl)
    lines += ["", f"## 매도 이유별 (전체 기간, 기본값)", "", "| 이유 | 횟수 | 손익 합계 |", "|---|---|---|"]
    names = {"TAKE_PROFIT": "목표가 도달", "STOP_RANGE_LOW": "범위 최저가 이탈(손절)", "FLAT_BY_CLOSE": "15:10 청산",
             "FLAT_LAST_BAR": "마지막 봉 청산"}
    for k, v in sorted(reasons.items(), key=lambda kv: -len(kv[1])):
        lines.append(f"| {names.get(k, k)} | {len(v)} | {sum(v):+,}원 |")
    lines += [
        "",
        "## 읽는 법",
        "",
        "- 개발 구간에서 고른 설정이 **검증 구간에서도** 수익이 나는지 본다. 검증 구간에서 무너지면 우연이다.",
        f"- 최대 낙폭은 계획서 기준 {PASS_MAX_MDD_PCT:.0f}% 미만이어야 한다. 하루 평균 거래가 많을수록 수수료·호가 차이 부담이 커진다.",
        "- 이 백테스트는 1분봉 종가로 체결을 근사한다. 실제로는 호가가 비어 있거나 더 불리하게 체결될 수 있어 결과가 실제보다 좋게 나오기 쉽다.",
        "",
    ]
    out = Path(reports_dir) / "backtest"
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"intraday-{symbol}-{datetime.now(KST):%Y%m%d-%H%M}.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path

