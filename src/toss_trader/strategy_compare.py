"""매매 방식 비교 백테스트: 지금 전략(추세 추종) vs 평균 회귀 vs 돌파 매매 vs 그냥 보유.

`scripts/backtest.py --compare`로 실행한다. 검증 구간 잠금 파일은 쓰지 않는다(전략 버전 평가가 아니라 방식 비교).

공정한 비교를 위해 모든 방식이 같은 조건을 쓴다.
- 같은 데이터·기간, 같은 초기금·예비금(매수 예산 = 현금 − 예비금), 정수 주
- 판단은 그날 종가로 근사: 매수 = 종가 + 1틱, 매도 = 종가 − 1틱, 수수료는 실제 계산식
- 지표는 그날까지의 데이터만 쓴다(미래 데이터 없음)

규칙은 널리 알려진 기본형을 그대로 쓴다(이 데이터에 맞춰 고르지 않음).
- 평균 회귀: Connors RSI(2) — 종가 > 200일 평균이고 RSI(2) < 10이면 매수, 종가 > 5일 평균이면 매도
- 돌파 매매: Donchian(터틀) — 종가 > 직전 20일 최고가면 매수, 종가 < 직전 10일 최저가면 매도
- 그냥 보유: 첫날 예산만큼 사서 끝까지 보유
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from toss_trader.backtest import (
    BacktestData,
    BacktestResult,
    RoundTrip,
    analysis_days,
    buy_and_hold,
    data_availability,
    run_backtest,
    split_periods,
    yearly_breakdown,
)
from toss_trader.config import RiskConfig, StrategyConfig
from toss_trader.money import estimate_commission, round_to_tick, tick_size

KST = ZoneInfo("Asia/Seoul")


# ---------------------------------------------------------------- 지표 (모두 그날까지의 데이터만 사용)


def sma(values: list[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    s = 0.0
    for i, v in enumerate(values):
        s += v
        if i >= n:
            s -= values[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def rsi(values: list[float], n: int) -> list[float | None]:
    """Wilder RSI."""
    out: list[float | None] = [None] * len(values)
    if len(values) <= n:
        return out
    gains = [max(values[i] - values[i - 1], 0.0) for i in range(1, len(values))]
    losses = [max(values[i - 1] - values[i], 0.0) for i in range(1, len(values))]
    ag, al = sum(gains[:n]) / n, sum(losses[:n]) / n
    for i in range(n, len(values)):
        if i > n:
            ag = (ag * (n - 1) + gains[i - 1]) / n
            al = (al * (n - 1) + losses[i - 1]) / n
        out[i] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    return out


def rolling_max_before(values: list[float], n: int) -> list[float | None]:
    """i일 직전 n일(i 제외)의 최댓값."""
    return [max(values[i - n : i]) if i >= n else None for i in range(len(values))]


def rolling_min_before(values: list[float], n: int) -> list[float | None]:
    return [min(values[i - n : i]) if i >= n else None for i in range(len(values))]


# ---------------------------------------------------------------- 규칙


Signal = Callable[[int, bool], str | None]  # (오늘 인덱스, 보유 중?) → "BUY" | "SELL" | None


@dataclass(frozen=True)
class Rule:
    key: str
    label: str
    summary: str
    build: Callable[[BacktestData], Signal]


def _mean_reversion(data: BacktestData) -> Signal:
    c = [float(b.close) for b in data.bars]
    r2, ma200, ma5 = rsi(c, 2), sma(c, 200), sma(c, 5)

    def sig(i: int, holding: bool) -> str | None:
        if not holding:
            if r2[i] is not None and ma200[i] is not None and c[i] > ma200[i] and r2[i] < 10:
                return "BUY"
        elif ma5[i] is not None and c[i] > ma5[i]:
            return "SELL"
        return None

    return sig


def _breakout(data: BacktestData) -> Signal:
    c = [float(b.close) for b in data.bars]
    hi20 = rolling_max_before([float(b.high) for b in data.bars], 20)
    lo10 = rolling_min_before([float(b.low) for b in data.bars], 10)

    def sig(i: int, holding: bool) -> str | None:
        if not holding:
            if hi20[i] is not None and c[i] > hi20[i]:
                return "BUY"
        elif lo10[i] is not None and c[i] < lo10[i]:
            return "SELL"
        return None

    return sig


def _buy_hold(data: BacktestData) -> Signal:
    return lambda i, holding: None if holding else "BUY"


RULES: list[Rule] = [
    Rule("mean_reversion", "평균 회귀", "200일선 위에서 RSI(2) < 10이면 매수 → 종가 > 5일선이면 매도", _mean_reversion),
    Rule("breakout", "돌파 매매", "직전 20일 최고가 돌파 시 매수 → 직전 10일 최저가 이탈 시 매도", _breakout),
    Rule("buy_hold", "그냥 보유", "첫날 예산만큼 사서 끝까지 보유", _buy_hold),
]


def run_rule(
    data: BacktestData, rule: Rule, risk: RiskConfig, *, start: date, end: date, commission_rate: Decimal
) -> BacktestResult:
    signal = rule.build(data)
    res = BacktestResult(initial=risk.initial_capital_krw)
    cash, qty, cost_basis = risk.initial_capital_krw, 0, 0
    entry: dict[str, Any] | None = None
    for i, bar in enumerate(data.bars):
        t = bar.date
        if t < start or t > end:
            continue
        close = int(bar.close)
        tick = tick_size(close, is_etf=True)
        action = signal(i, qty > 0)
        if action == "BUY" and qty == 0:
            price = round_to_tick(close + tick, is_etf=True, direction="up")
            budget = max(cash - risk.cash_reserve_krw, 0)
            n = budget // price
            while n > 0 and n * price + estimate_commission(n * price, commission_rate) > budget:
                n -= 1
            if n > 0:
                fee = estimate_commission(n * price, commission_rate)
                cash -= n * price + fee
                res.total_costs += fee
                qty, cost_basis = n, n * price
                entry = {"date": t, "price": price, "fee": fee}
        elif action == "SELL" and qty > 0 and entry is not None:
            price = round_to_tick(close - tick, is_etf=True, direction="down")
            proceeds = qty * price
            fee = estimate_commission(proceeds, commission_rate)
            cash += proceeds - fee
            res.total_costs += fee
            costs = entry["fee"] + fee
            res.round_trips.append(
                RoundTrip(entry["date"], t, qty, entry["price"], price, costs, proceeds - cost_basis - costs, "RULE_EXIT")
            )
            qty, cost_basis, entry = 0, 0, None
        if qty > 0:
            res.days_in_market += 1
        res.equity_curve.append((t, cash + qty * close))
    if entry is not None:
        res.open_position_costs = entry["fee"]
    return res


# ---------------------------------------------------------------- 보고서


def compare(
    data: BacktestData, cfg: StrategyConfig, risk: RiskConfig, *, start: date, end: date, commission_rate: Decimal
) -> list[tuple[str, str, BacktestResult]]:
    out = [(f"추세 추종 (지금 v{cfg.version})", "추세(현재가 > 20일 > 60일 평균) + 시장 흐름 + 이벤트 거부권, "
            f"손절 {cfg.exit.stop_loss_pct}%·20일선 이탈 시 매도",
            run_backtest(data, cfg, risk, start=start, end=end, commission_rate=commission_rate))]
    for rule in RULES:
        out.append((rule.label, rule.summary,
                    run_rule(data, rule, risk, start=start, end=end, commission_rate=commission_rate)))
    return out


def _row(label: str, res: BacktestResult) -> str:
    m = res.metrics()
    wr = f"{m['win_rate'] * 100:.0f}%" if m["win_rate"] is not None else "-"
    pf = m["profit_factor"] if m["profit_factor"] is not None else "-"
    return (f"| {label} | {m['return_pct']:+.1f}% | {m['max_drawdown_pct']:.1f}% | {m['round_trips']} | {wr} | {pf} | "
            f"{m['exposure_pct']:.0f}% | {m['total_costs']:,}원 |")


_HEAD = ("| 방식 | 수익률 | 최대 낙폭 | 왕복 거래 | 승률 | 손익비(PF) | 보유 기간 | 비용 |\n"
         "|---|---|---|---|---|---|---|---|")


def write_compare_report(
    data: BacktestData, cfg: StrategyConfig, risk: RiskConfig, reports_dir: Path, *, commission_rate: Decimal,
    warmup: int = 260, start: date | None = None, notes: list[str] | None = None,
) -> Path:
    days = analysis_days(data, warmup, start)
    dev, val = split_periods(days)
    periods = [("전체", days[0], days[-1]), ("개발 구간", dev[0], dev[-1]), ("검증 구간", val[0], val[-1])]
    results = {name: compare(data, cfg, risk, start=a, end=b, commission_rate=commission_rate)
               for name, a, b in periods}

    lines = [
        "# 매매 방식 비교 백테스트",
        "",
        f"- 생성: {datetime.now(KST).isoformat(timespec='seconds')}",
        f"- 대상: {data.symbol} · 초기금 {risk.initial_capital_krw:,}원 · 예비금 {risk.cash_reserve_krw:,}원 · "
        f"수수료율 {commission_rate}",
        f"- 데이터 시작일: {data_availability(data)}",
        "- 모든 방식이 같은 데이터·기간·예산·비용(종가 ± 1틱, 실제 수수료 계산식)을 쓴다. 뉴스 근거는 제외",
        "- 규칙은 널리 알려진 기본형 그대로다(이 데이터에 맞춰 숫자를 고르지 않음)",
    ]
    lines += [f"- {n}" for n in notes or []]
    lines += ["", "## 방식", ""]
    for label, summary, _ in results["전체"]:
        lines.append(f"- **{label}**: {summary}")
    for name, a, b in periods:
        lines += ["", f"## {name}: {a} ~ {b}", "", _HEAD]
        lines += [_row(label, res) for label, _, res in results[name]]

    lines += ["", "## 연도별 수익률 (전체 기간)", ""]
    full = results["전체"]
    by_label = {label: {y["year"]: y for y in yearly_breakdown(res)} for label, _, res in full}
    years = sorted({y for v in by_label.values() for y in v})
    lines.append("| 연도 | " + " | ".join(label for label, _, _ in full) + " |")
    lines.append("|---|" + "---|" * len(full))
    for y in years:
        cells = []
        for label, _, _ in full:
            r = by_label[label].get(y)
            cells.append(f"{r['return_pct']:+.1f}% (낙폭 {r['max_drawdown_pct']:.0f}%)" if r else "-")
        lines.append(f"| {y} | " + " | ".join(cells) + " |")

    bh = buy_and_hold(data, days[0], days[-1])
    lines += [
        "",
        "## 읽는 법",
        "",
        "- **수익률**만 보지 말고 **최대 낙폭**(가장 크게 잃었던 비율)을 같이 본다. 계획서 합격 기준은 최대 낙폭 10% 미만이다.",
        "- **보유 기간**이 짧은 방식은 그만큼 현금으로 쉬는 날이 많다. 상승장에서는 수익을 놓치고, 폭락장에서는 손실을 피한다.",
        "- **개발 구간**에서 좋은 방식을 고르고, **검증 구간**에서도 비슷하게 좋은지 확인한다. 검증 구간 결과를 보고 숫자를"
        " 다시 고치면 과거에만 맞춘 전략(과적합)이 된다.",
        f"- 참고: 같은 전체 기간 종가 기준 단순 보유는 수익률 {bh['return_pct']:+.1f}%, 최대 낙폭 {bh['max_drawdown_pct']:.1f}%"
        " (예산·수수료 미반영).",
        "- 과거 결과는 미래 수익을 보장하지 않는다. 방식을 바꾸면 새 전략 버전으로 페이퍼 운영부터 다시 검증한다.",
        "",
    ]
    out_dir = Path(reports_dir) / "backtest"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"compare-{datetime.now(KST):%Y%m%d-%H%M}.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path
