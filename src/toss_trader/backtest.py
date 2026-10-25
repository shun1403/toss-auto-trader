"""백테스트와 근거별 검증 (계획서 10절 Task 10, 6.11).

- 라이브와 같은 함수(`compute_snapshot` → `decide`)를 날짜마다 다시 돌린다. 판단 시점(t)에는 t 이전 데이터만 쓴다.
- 15:00 판단은 일봉 종가로 근사하고 슬리피지 1틱을 더한다(매수 = 종가+1틱, 매도 = 종가−1틱).
- 장중 손절은 다음 날부터 저가로 감시한다: 저가 ≤ 손절선이면 min(시가, 손절선) − 1틱에 매도.
- 수수료(추정 올림)·세금(국내 주식형 ETF 매도세 없음) 반영, 정수 주.
- 뉴스는 과거 재현이 불완전해 제외한다(V1 통과로 간주). 페이퍼·실거래 전진 기록으로 평가한다.
- 손실 한도 중지는 적용하지 않고 "발동했을 날 수"만 센다(실거래에서는 사람이 재개해야 하므로).
- 구간: 앞 2/3 개발, 뒤 1/3 검증. 검증 구간은 전략 버전별로 한 번만 평가한다(잠금 파일).
"""

from __future__ import annotations

import bisect
import csv
import math
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from toss_trader.config import RiskConfig, StrategyConfig
from toss_trader.evidence import Decision, EvidenceInputs, decide
from toss_trader.insights.events import EventCalendar, EventCheck, check_events
from toss_trader.insights.market_job import DailyBar, FlowDay, MarketInputs, compute_snapshot
from toss_trader.insights.reader import InsightRead, InsightStatus
from toss_trader.market_data import Quote
from toss_trader.money import estimate_commission, round_to_tick, tick_size

KST = ZoneInfo("Asia/Seoul")
WINDOW = 320  # 지표 계산에 필요한 과거 일수(1년 분포 250 + 여유)
PASS_MIN_TRIPS = 20
PASS_MAX_MDD_PCT = 10.0


class ValidationLockError(RuntimeError):
    pass


@dataclass(frozen=True)
class Bar:
    date: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


@dataclass
class BacktestData:
    bars: list[Bar]
    kospi: list[DailyBar]
    flows: list[FlowDay]
    spy: list[DailyBar]
    events: EventCalendar | None
    forecasts: dict[date, list[float]]  # 날짜 → 5일 누적 로그수익률 21개 분위수
    quantile_levels: list[float] = field(
        default_factory=lambda: [0.01] + [round(0.05 * i, 2) for i in range(1, 20)] + [0.99]
    )
    symbol: str = "496080"


@dataclass(frozen=True)
class RoundTrip:
    entry_date: date
    exit_date: date
    qty: int
    entry_price: int
    exit_price: int
    costs: int
    pnl: int  # 비용 차감 후
    exit_reason: str


@dataclass
class BacktestResult:
    initial: int
    decisions: list[tuple[date, str, tuple[str, ...]]] = field(default_factory=list)
    round_trips: list[RoundTrip] = field(default_factory=list)
    equity_curve: list[tuple[date, int]] = field(default_factory=list)
    total_costs: int = 0
    open_position_costs: int = 0
    drawdown_halt_days: int = 0
    daily_loss_halt_days: int = 0

    @property
    def final_equity(self) -> int:
        return self.equity_curve[-1][1] if self.equity_curve else self.initial

    def metrics(self) -> dict[str, Any]:
        trips = self.round_trips
        wins = [t.pnl for t in trips if t.pnl > 0]
        losses = [t.pnl for t in trips if t.pnl <= 0]
        gross = sum(abs(t.pnl + t.costs) for t in trips)
        return {
            "net_pnl": self.final_equity - self.initial,
            "return_pct": round((self.final_equity - self.initial) / self.initial * 100, 2),
            "max_drawdown_pct": round(max_drawdown_pct([e for _, e in self.equity_curve] or [self.initial]), 2),
            "round_trips": len(trips),
            "win_rate": round(len(wins) / len(trips), 3) if trips else None,
            "profit_factor": round(sum(wins) / abs(sum(losses)), 2) if losses and sum(losses) != 0 else None,
            "payoff_ratio": round((sum(wins) / len(wins)) / abs(sum(losses) / len(losses)), 2)
            if wins and losses and sum(losses) != 0 else None,
            "total_costs": self.total_costs,
            "cost_share": round(self.total_costs / gross, 3) if gross else None,
            "drawdown_halt_days": self.drawdown_halt_days,
            "daily_loss_halt_days": self.daily_loss_halt_days,
        }


def max_drawdown_pct(equity: list[int | float]) -> float:
    peak, mdd = float(equity[0]), 0.0
    for e in equity:
        peak = max(peak, float(e))
        if peak > 0:
            mdd = max(mdd, (peak - float(e)) / peak * 100)
    return mdd


def split_periods(days: list[date]) -> tuple[list[date], list[date]]:
    cut = len(days) * 2 // 3
    return days[:cut], days[cut:]


# ---------------------------------------------------------------- 시뮬레이션


def _slice_before(rows: list[Any], dates: list[date], t: date, n: int) -> list[Any]:
    i = bisect.bisect_right(dates, t)
    return rows[max(0, i - n) : i]


def _ok(data: dict[str, Any], name: str) -> InsightRead:
    return InsightRead(InsightStatus.OK, data, Path(name), 0.0)


def run_backtest(
    data: BacktestData,
    cfg: StrategyConfig,
    risk: RiskConfig,
    *,
    start: date,
    end: date,
    commission_rate: Decimal,
    use_events: bool = True,
) -> BacktestResult:
    bars = data.bars
    bar_dates = [b.date for b in bars]
    k_dates = [k.date for k in data.kospi]
    f_dates = [f.date for f in data.flows]
    s_dates = [s.date for s in data.spy]
    closes = [DailyBar(b.date, b.close) for b in bars]
    news_pass = _ok({"status": "OK", "market_risk": "LOW", "summary": "백테스트: 뉴스 제외", "drivers": []}, "news")
    calendar = data.events or EventCalendar(updated=start, events=[])

    res = BacktestResult(initial=risk.initial_capital_krw)
    cash = risk.initial_capital_krw
    qty = 0
    cost_basis = 0
    entry: dict[str, Any] | None = None
    peak = cash
    realized_by_day: dict[date, int] = {}

    def sell(t: date, price: int, reason: str) -> None:
        nonlocal cash, qty, cost_basis, entry
        assert entry is not None
        proceeds = qty * price
        fee = estimate_commission(proceeds, commission_rate)
        cash += proceeds - fee
        res.total_costs += fee
        costs = entry["fee"] + fee
        pnl = proceeds - cost_basis - costs
        res.round_trips.append(RoundTrip(entry["date"], t, qty, entry["price"], price, costs, pnl, reason))
        realized_by_day[t] = realized_by_day.get(t, 0) + pnl
        qty, cost_basis, entry = 0, 0, None

    for i, bar in enumerate(bars):
        t = bar.date
        if t < start or t > end:
            continue
        close = int(bar.close)
        tick = tick_size(close, is_etf=True)

        # 장중 손절 (매수 다음 날부터)
        if qty > 0 and entry is not None and entry["date"] < t:
            stop = Decimal(cost_basis) / qty * (1 - cfg.exit.stop_loss_pct / 100)
            if bar.low <= stop:
                stop_px = round_to_tick(int(stop), is_etf=True, direction="down")
                fill = min(int(bar.open), stop_px) - tick_size(stop_px, is_etf=True)
                sell(t, fill, "STOP_LOSS_INTRADAY")

        snap = compute_snapshot(
            MarketInputs(
                today=t,
                etf=closes[max(0, i - WINDOW) : i],
                kospi=_slice_before(data.kospi, k_dates, t, WINDOW + 1),
                flows=_slice_before(data.flows, f_dates, t, WINDOW + 1),
                spy=_slice_before(data.spy, s_dates, t, 10),
                usdkrw_history=[],
                usdkrw_now=None,
            ),
            cfg,
            generated_at=datetime(t.year, t.month, t.day, 14, 30, tzinfo=KST),
        )
        fq = data.forecasts.get(t)
        forecast = (
            _ok({"status": "OK", "model_size": "rolling", "quantile_levels": data.quantile_levels,
                 "quantiles": fq, "generated_at": f"{t.isoformat()}T14:40:00+09:00"}, "forecast")
            if fq else InsightRead(InsightStatus.MISSING, None, Path("forecast"))
        )
        q90_hist = []
        for d in bar_dates[max(0, i - 4) : i + 1]:
            q = data.forecasts.get(d)
            if q:
                q90_hist.append(math.expm1(q[data.quantile_levels.index(0.9)]))
        events = check_events(calendar, t, max_age_days=10**6) if use_events else EventCheck(False, [])
        now = datetime(t.year, t.month, t.day, 15, 0, tzinfo=KST)
        inp = EvidenceInputs(
            now=now, symbol=data.symbol, name=data.symbol,
            quote=Quote(data.symbol, close, now, "ws", False),
            best_ask=round_to_tick(close + tick, is_etf=True, direction="up"),
            best_bid=round_to_tick(close - tick, is_etf=True, direction="down"),
            market=_ok(snap.to_json(), "market"), news=news_pass, forecast=forecast, events=events,
            warnings=[], trading_suspended=False, liquidation_trading=False,
            position_qty=qty, avg_cost=Decimal(cost_basis) / qty if qty else None,
            buy_budget=max(cash - risk.cash_reserve_krw, 0), commission_rate=commission_rate,
            recent_forecast_q90=q90_hist,
        )
        d = decide(inp, cfg)
        res.decisions.append((t, d.decision.value, tuple(d.reason_codes)))
        if d.decision is Decision.BUY and d.qty and d.limit_price:
            amount = d.qty * d.limit_price
            fee = estimate_commission(amount, commission_rate)
            cash -= amount + fee
            res.total_costs += fee
            qty, cost_basis = d.qty, amount
            entry = {"date": t, "price": d.limit_price, "fee": fee}
        elif d.decision is Decision.SELL and d.limit_price and qty > 0:
            sell(t, d.limit_price, ",".join(d.reason_codes))

        equity = cash + qty * close
        res.equity_curve.append((t, equity))
        peak = max(peak, equity)
        if peak - equity >= risk.max_drawdown_krw:
            res.drawdown_halt_days += 1
        if realized_by_day.get(t, 0) <= -risk.daily_realized_loss_limit_krw:
            res.daily_loss_halt_days += 1

    if entry is not None:
        res.open_position_costs = entry["fee"]
    return res


# ---------------------------------------------------------------- 근거별 비교 (ablation)


@dataclass
class AblationRow:
    variant: str
    result: BacktestResult | None
    skipped_reason: str = ""


def _with_l2_status(cfg: StrategyConfig, status: str | None) -> StrategyConfig:
    if status is None:
        return cfg
    m = cfg.market
    items = {k: getattr(m, k).model_copy(update={"status": status})
             for k in ("kospi_regime", "flow", "overseas", "fx", "volatility")}
    return cfg.model_copy(update={"market": m.model_copy(update=items)})


def run_ablation(
    data: BacktestData, cfg: StrategyConfig, risk: RiskConfig, *, start: date, end: date, commission_rate: Decimal
) -> list[AblationRow]:
    shadow_l3 = cfg.model_copy(update={"forecast": cfg.forecast.model_copy(update={"status": "shadow"})})
    active_l3 = cfg.model_copy(update={"forecast": cfg.forecast.model_copy(update={"status": "active"})})
    variants = [
        ("L1", _with_l2_status(shadow_l3, "shadow"), False),
        ("L1+L2", shadow_l3, False),
        ("L1+L2+V2", shadow_l3, True),
        ("L1+L2+L3+V2", active_l3, True),
    ]
    rows = []
    for name, vcfg, events in variants:
        if "L3" in name and not data.forecasts:
            rows.append(AblationRow(name, None, "Timestral 롤링 예측 데이터 없음"))
            continue
        rows.append(AblationRow(name, run_backtest(data, vcfg, risk, start=start, end=end,
                                                   commission_rate=commission_rate, use_events=events)))
    return rows


def interval_coverage(
    forecasts: dict[date, list[float]], realized: dict[date, float], levels: list[float]
) -> dict[str, Any]:
    """80% 예측구간(q10~q90)의 실제 적중률. 6.11 기준 70~90%."""
    lo_i, hi_i = levels.index(0.1), levels.index(0.9)
    hits = n = 0
    for d, q in forecasts.items():
        if d not in realized:
            continue
        n += 1
        hits += math.expm1(q[lo_i]) <= realized[d] <= math.expm1(q[hi_i])
    cov = hits / n if n else None
    return {"n": n, "coverage": cov, "in_target_range": cov is not None and 0.7 <= cov <= 0.9}


def realized_forward_returns(bars: list[Bar], horizon: int = 5) -> dict[date, float]:
    """t일 판단 기준 향후 horizon거래일 누적수익률: t일 이후 horizon번째 종가 / t−1일 종가 − 1."""
    out = {}
    for i in range(1, len(bars) - horizon + 1):
        out[bars[i].date] = float(bars[i + horizon - 1].close / bars[i - 1].close) - 1
    return out


# ---------------------------------------------------------------- 보고서


def _fmt_metrics_row(name: str, m: dict[str, Any]) -> str:
    def f(v: Any) -> str:
        return "-" if v is None else (f"{v:,}" if isinstance(v, int) else str(v))

    return (f"| {name} | {f(m['net_pnl'])} | {f(m['return_pct'])}% | {f(m['max_drawdown_pct'])}% | "
            f"{f(m['round_trips'])} | {f(m['win_rate'])} | {f(m['profit_factor'])} | {f(m['payoff_ratio'])} | "
            f"{f(m['total_costs'])} | {f(m['cost_share'])} |")


_HEADER = ("| 조합 | 손익(원) | 수익률 | 최대낙폭 | 왕복 거래 | 승률 | 손익비(PF) | 평균손익비 | 비용(원) | 비용 비중 |\n"
           "|---|---|---|---|---|---|---|---|---|---|")


def passes(m: dict[str, Any]) -> bool:
    return m["net_pnl"] > 0 and m["max_drawdown_pct"] < PASS_MAX_MDD_PCT and m["round_trips"] >= PASS_MIN_TRIPS


def write_report(
    data: BacktestData,
    cfg: StrategyConfig,
    risk: RiskConfig,
    reports_dir: Path,
    *,
    commission_rate: Decimal,
    warmup: int = 260,
    notes: list[str] | None = None,
    force: bool = False,
) -> Path:
    out_dir = Path(reports_dir) / "backtest"
    out_dir.mkdir(parents=True, exist_ok=True)
    lock = out_dir / f".validation-{cfg.version}.lock"
    if lock.exists() and not force:
        raise ValidationLockError(
            f"전략 v{cfg.version}의 검증 구간은 이미 평가했다({lock.read_text(encoding='utf-8').strip()}). "
            "기준을 바꿨다면 새 전략 버전으로 올리고, 꼭 재평가해야 하면 --force(보고서에 기록됨)"
        )
    days = [b.date for b in data.bars][warmup:]
    dev, val = split_periods(days)
    abl = run_ablation(data, cfg, risk, start=dev[0], end=dev[-1], commission_rate=commission_rate)
    dev_res = run_backtest(data, cfg, risk, start=dev[0], end=dev[-1], commission_rate=commission_rate)
    val_res = run_backtest(data, cfg, risk, start=val[0], end=val[-1], commission_rate=commission_rate)
    vm = val_res.metrics()
    ok = passes(vm)

    lines = [
        f"# 백테스트 보고서 — 전략 v{cfg.version}",
        "",
        f"- 생성: {datetime.now(KST).isoformat(timespec='seconds')}",
        f"- 대상: {data.symbol} · 수수료율 {commission_rate} · 초기금 {risk.initial_capital_krw:,}원 · "
        f"예비금 {risk.cash_reserve_krw:,}원",
        f"- 개발 구간: {dev[0]} ~ {dev[-1]} ({len(dev)}일) / 검증 구간: {val[0]} ~ {val[-1]} ({len(val)}일)",
        "- 판단은 종가 근사 + 슬리피지 1틱, 뉴스(V1)는 제외, 손실 한도 중지는 미적용(발동일 수만 집계)",
    ]
    if force and lock.exists():
        lines.append(f"- **주의: 검증 구간 재평가(--force).** 이전 평가: {lock.read_text(encoding='utf-8').strip()}")
    for n in notes or []:
        lines.append(f"- {n}")
    lines += [
        "",
        "## 합격 기준 (검증 구간)",
        "",
        f"비용 포함 손익 > 0, 최대 낙폭 < {PASS_MAX_MDD_PCT:.0f}%, 왕복 거래 {PASS_MIN_TRIPS}회 이상 → "
        f"**{'합격' if ok else '불합격'}**",
        "",
        _HEADER,
        _fmt_metrics_row("개발 구간", dev_res.metrics()),
        _fmt_metrics_row("검증 구간", vm),
        "",
        f"손실 한도가 적용됐다면: 최고점 대비 손실 중지 발동 {vm['drawdown_halt_days']}일, "
        f"일일 손실 중지 발동 {vm['daily_loss_halt_days']}일 (검증 구간)",
        "",
        "## 근거별 비교 (개발 구간)",
        "",
        _HEADER,
    ]
    for row in abl:
        lines.append(_fmt_metrics_row(row.variant, row.result.metrics()) if row.result
                     else f"| {row.variant} | 건너뜀: {row.skipped_reason} |||||||||")
    lines += ["", "## Timestral 80% 예측구간 적중률 (롤링, 그 시점까지 데이터만 사용)", ""]
    if data.forecasts:
        cov = interval_coverage(data.forecasts, realized_forward_returns(data.bars), data.quantile_levels)
        lines.append(f"- 표본 {cov['n']}개, 적중률 {cov['coverage']:.1%} → 기준(70~90%) "
                     f"{'충족' if cov['in_target_range'] else '미충족'}")
    else:
        lines.append("- 롤링 예측 데이터 없음 (`forecast/rolling.py` 실행 후 다시 생성)")
    lines += [
        "",
        "## 근거 활성화 판단 (6.11)",
        "",
        "- L2 각 항목: 위 비교에서 항목을 넣었을 때 검증 구간 최대 낙폭이 줄거나 비용 포함 손익이 늘고, "
        "거래 20회 이상이 유지되는지 확인해 사용자가 결정한다.",
        "- L3: 적중률 70~90% + 검증 구간 개선 + 페이퍼 전진 적중률 — 세 조건을 모두 충족해야 active.",
        "- 근거 활성화나 기준값 변경은 새 전략 버전이며 백테스트부터 다시 검증한다.",
        "",
    ]
    path = out_dir / f"{cfg.version}.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    lock.write_text(f"{datetime.now(KST).isoformat(timespec='seconds')} 검증 {'합격' if ok else '불합격'}",
                    encoding="utf-8")
    return path


# ---------------------------------------------------------------- 데이터 파일


def save_bars_csv(path: Path, bars: list[Bar]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["date", "open", "high", "low", "close"])
        for b in bars:
            w.writerow([b.date.isoformat(), b.open, b.high, b.low, b.close])


def load_bars_csv(path: Path) -> list[Bar]:
    with path.open(encoding="utf-8") as f:
        return [
            Bar(date.fromisoformat(r["date"]), Decimal(r["open"]), Decimal(r["high"]), Decimal(r["low"]),
                Decimal(r["close"]))
            for r in csv.DictReader(f)
        ]


def splice_proxy(proxy: list[Bar], etf: list[Bar]) -> tuple[list[Bar], Decimal]:
    """ETF 상장 이전 구간을 대리 지표(KODEX 200)로 채운다. 대리 지표는 ETF 첫날 가격 수준으로 환산한다."""
    first = etf[0]
    ref = next((b for b in reversed(proxy) if b.date <= first.date), None)
    if ref is None:
        raise ValueError("대리 지표에 ETF 상장일 이전 데이터가 없음")
    factor = first.close / ref.close
    q = Decimal(1)
    scaled = [
        Bar(b.date, (b.open * factor).quantize(q), (b.high * factor).quantize(q), (b.low * factor).quantize(q),
            (b.close * factor).quantize(q))
        for b in proxy if b.date < first.date
    ]
    return scaled + etf, factor
