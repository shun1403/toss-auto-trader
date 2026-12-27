"""백테스트와 근거별 검증 (계획서 10절 Task 10, 6.11).

- 라이브와 같은 함수(`compute_snapshot` → `decide`)를 날짜마다 다시 돌린다. 판단 시점(t)에는 t 이전 데이터만 쓴다.
- 15:00 판단은 일봉 종가로 근사하고 슬리피지 1틱을 더한다(매수 = 종가+1틱, 매도 = 종가−1틱).
- 장중 손절은 다음 날부터 저가로 감시한다: 저가 ≤ 손절선이면 min(시가, 손절선) − 1틱에 매도.
- 수수료(추정 올림)·세금(국내 주식형 ETF 매도세 없음) 반영, 정수 주.
- 뉴스는 과거 재현이 불완전해 제외한다(V1 통과로 간주). 페이퍼·실거래 전진 기록으로 평가한다.
- 손실 한도 중지는 적용하지 않고 "발동했을 날 수"만 센다(실거래에서는 사람이 재개해야 하므로).
- 구간: 앞 2/3 개발, 뒤 1/3 검증. 검증 구간은 전략 버전별로 한 번만 평가한다(잠금 파일).
- 하프 켈리 성향(sizing.mode = half_kelly)은 나눠 사고 나눠 판다. 매도 한 번(일부든 전부든)을 왕복 거래 1건으로 세고,
  매수 수수료는 판 주수만큼 나눠 싣는다. `write_kelly_report`가 기존 성향 3종과 나란히 비교한다(개발 구간만).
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
    others: dict[str, list[Bar]] = field(default_factory=dict)  # 비교용 다른 종목(예: "us" = 미국 S&P500 ETF)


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
    days_in_market: int = 0  # 종가 기준 보유 중이던 날 수
    fills: list[tuple[date, str, int, int, int]] = field(default_factory=list)  # (날짜, BUY|SELL, 주수, 가격, 수수료)
    weight_sum: float = 0.0  # 날마다 종가 기준 비중(보유 평가 ÷ 평가자산)의 합
    pending_tax: int = 0  # 끝까지 보유한 과세 종목을 마지막 날 팔았다면 낼 세금(세후 수익률 계산용)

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
            "exposure_pct": round(self.days_in_market / len(self.equity_curve) * 100, 1) if self.equity_curve else 0.0,
            "return_after_tax_pct": round((self.final_equity - self.pending_tax - self.initial) / self.initial * 100, 2),
            "orders": len(self.fills),
            "avg_weight_pct": round(self.weight_sum / len(self.equity_curve) * 100, 1) if self.equity_curve else 0.0,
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
    closes = [DailyBar(b.date, b.close, b.high, b.low) for b in bars]
    news_pass = _ok({"status": "OK", "market_risk": "LOW", "summary": "백테스트: 뉴스 제외", "drivers": []}, "news")
    calendar = data.events or EventCalendar(updated=start, events=[])

    res = BacktestResult(initial=risk.initial_capital_krw)
    cash = risk.initial_capital_krw
    qty = 0
    cost_basis = 0
    entry: dict[str, Any] | None = None
    peak = cash
    realized_by_day: dict[date, int] = {}

    last_trade: date | None = None
    lookback = WINDOW
    if cfg.sizing.mode == "half_kelly":  # 켈리 평균 추정 창이 길면 그만큼 더 본다(실운영 market_job과 같게)
        lookback = max(WINDOW, cfg.kelly.mean_window_days + 30)

    def sell(t: date, price: int, reason: str, n: int | None = None) -> None:
        """n주를 판다(None이면 전량). 원가와 매수 수수료는 판 주수 비율만큼 덜어낸다."""
        nonlocal cash, qty, cost_basis, entry, last_trade
        assert entry is not None
        n = qty if n is None else min(n, qty)
        proceeds = n * price
        fee = estimate_commission(proceeds, commission_rate)
        cash += proceeds - fee
        res.total_costs += fee
        res.fills.append((t, "SELL", n, price, fee))
        last_trade = t
        basis = cost_basis * n // qty
        entry_fee = entry["fee"] * n // qty
        costs = entry_fee + fee
        pnl = proceeds - basis - costs
        res.round_trips.append(RoundTrip(entry["date"], t, n, entry["price"], price, costs, pnl, reason))
        realized_by_day[t] = realized_by_day.get(t, 0) + pnl
        qty, cost_basis = qty - n, cost_basis - basis
        entry = {**entry, "fee": entry["fee"] - entry_fee} if qty else None

    for i, bar in enumerate(bars):
        t = bar.date
        if t < start or t > end:
            continue
        close = int(bar.close)
        tick = tick_size(close, is_etf=True)

        # 장중 손절 (매수 다음 날부터). 돌파 매매는 손절 대신 직전 M일 최저가 이탈로 판다(종가 판단)
        if qty > 0 and entry is not None and entry["date"] < t and cfg.entry.rule == "trend":
            stop = Decimal(cost_basis) / qty * (1 - cfg.exit.stop_loss_pct / 100)
            if bar.low <= stop:
                stop_px = round_to_tick(int(stop), is_etf=True, direction="down")
                fill = min(int(bar.open), stop_px) - tick_size(stop_px, is_etf=True)
                sell(t, fill, "STOP_LOSS_INTRADAY")

        snap = compute_snapshot(
            MarketInputs(
                today=t,
                etf=closes[max(0, i - lookback) : i],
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
            recent_forecast_q90=q90_hist, equity=cash + qty * close, last_trade_date=last_trade,
        )
        d = decide(inp, cfg)
        res.decisions.append((t, d.decision.value, tuple(d.reason_codes)))
        if d.decision is Decision.BUY and d.qty and d.limit_price:
            amount = d.qty * d.limit_price
            fee = estimate_commission(amount, commission_rate)
            cash -= amount + fee
            res.total_costs += fee
            res.fills.append((t, "BUY", d.qty, d.limit_price, fee))
            last_trade = t
            if entry is None:
                entry = {"date": t, "price": d.limit_price, "fee": fee}
            else:  # 추가 매수(리밸런싱): 첫 매수일은 그대로, 매수가는 평균 단가
                entry = {"date": entry["date"], "price": (cost_basis + amount) // (qty + d.qty), "fee": entry["fee"] + fee}
            qty, cost_basis = qty + d.qty, cost_basis + amount
        elif d.decision is Decision.SELL and d.limit_price and qty > 0:
            sell(t, d.limit_price, ",".join(d.reason_codes), d.qty)

        equity = cash + qty * close
        res.equity_curve.append((t, equity))
        if qty > 0:
            res.days_in_market += 1
        if equity > 0:
            res.weight_sum += qty * close / equity
        peak = max(peak, equity)
        if peak - equity >= risk.drawdown_limit_krw(peak):
            res.drawdown_halt_days += 1
        if realized_by_day.get(t, 0) <= -risk.daily_loss_limit_krw(peak):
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
    start: date | None = None,
) -> Path:
    out_dir = Path(reports_dir) / "backtest"
    out_dir.mkdir(parents=True, exist_ok=True)
    lock = out_dir / f".validation-{cfg.version}.lock"
    if lock.exists() and not force:
        raise ValidationLockError(
            f"전략 v{cfg.version}의 검증 구간은 이미 평가했다({lock.read_text(encoding='utf-8').strip()}). "
            "기준을 바꿨다면 새 전략 버전으로 올리고, 꼭 재평가해야 하면 --force(보고서에 기록됨)"
        )
    days = analysis_days(data, warmup, start)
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
        f"- 데이터 시작일: {data_availability(data)}",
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
        *analysis_lines("개발 구간", data, dev_res, dev[0], dev[-1]),
        *analysis_lines("검증 구간", data, val_res, val[0], val[-1]),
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


# ---------------------------------------------------------------- 구간·손실 원인 분석


def data_availability(data: BacktestData) -> str:
    def first(rows):
        return rows[0].date.isoformat() if rows else "없음"

    return (f"가격 {first(data.bars)} · KOSPI {first(data.kospi)} · 수급 {first(data.flows)} · "
            f"SPY {first(data.spy)}")


def analysis_days(data: BacktestData, warmup: int, start: date | None) -> list[date]:
    """평가할 날짜. `start`가 있으면 그날부터(지표 계산용 과거 데이터는 그 이전 것을 쓴다)."""
    days = [b.date for b in data.bars][warmup:]
    if start is not None:
        days = [d for d in days if d >= start]
    if len(days) < 30:
        raise ValueError(f"평가할 날짜가 너무 적다: {len(days)}일")
    return days


def auto_start(data: BacktestData, warmup: int) -> date:
    """KOSPI·수급·SPY가 모두 있고, 그 뒤로 지표 계산에 필요한 기간(warmup 거래일)이 지난 첫날.

    지표 데이터가 없는 구간에서는 시장 흐름(L2)이 '데이터 없음'으로 매수를 막으므로, 근거별 비교가 공정하려면
    모든 입력이 갖춰진 뒤부터 평가해야 한다.
    """
    firsts = [rows[0].date for rows in (data.kospi, data.flows, data.spy) if rows]
    begin = max(firsts) if firsts else data.bars[0].date
    later = [b.date for b in data.bars if b.date >= begin]
    return later[min(warmup, len(later) - 1)]


def buy_and_hold(data: BacktestData, start: date, end: date) -> dict[str, float]:
    closes = [float(b.close) for b in data.bars if start <= b.date <= end]
    if len(closes) < 2:
        return {"return_pct": 0.0, "max_drawdown_pct": 0.0}
    return {"return_pct": round((closes[-1] / closes[0] - 1) * 100, 2),
            "max_drawdown_pct": round(max_drawdown_pct(closes), 2)}


def yearly_breakdown(res: BacktestResult) -> list[dict[str, Any]]:
    out = []
    by_year: dict[int, list[tuple[date, int]]] = {}
    for d, e in res.equity_curve:
        by_year.setdefault(d.year, []).append((d, e))
    prev_end = res.initial
    for year in sorted(by_year):
        pts = by_year[year]
        trips = [t for t in res.round_trips if t.exit_date.year == year]
        end = pts[-1][1]
        out.append({
            "year": year,
            "return_pct": round((end / prev_end - 1) * 100, 2) if prev_end else 0.0,
            "max_drawdown_pct": round(max_drawdown_pct([prev_end] + [e for _, e in pts]), 2),
            "trips": len(trips),
            "wins": sum(1 for t in trips if t.pnl > 0),
            "pnl": sum(t.pnl for t in trips),
        })
        prev_end = end
    return out


def exit_reason_stats(res: BacktestResult) -> list[dict[str, Any]]:
    stats: dict[str, dict[str, Any]] = {}
    for t in res.round_trips:
        key = t.exit_reason.split(",")[0] or "?"
        s = stats.setdefault(key, {"reason": key, "count": 0, "pnl": 0, "losses": 0})
        s["count"] += 1
        s["pnl"] += t.pnl
        s["losses"] += t.pnl <= 0
    return sorted(stats.values(), key=lambda s: s["pnl"])


def drawdown_episodes(res: BacktestResult, top: int = 3) -> list[dict[str, Any]]:
    """가장 깊었던 낙폭 구간: 고점일 → 저점일 → 회복일(없으면 None)."""
    eps: list[dict[str, Any]] = []
    peak_d, peak_v = None, None
    trough_d, trough_v = None, None
    for d, e in res.equity_curve:
        if peak_v is None or e >= peak_v:
            if peak_v is not None and trough_v is not None and trough_v < peak_v:
                eps.append({"peak": peak_d, "trough": trough_d, "recovered": d,
                            "depth_pct": round((peak_v - trough_v) / peak_v * 100, 2)})
            peak_d, peak_v, trough_d, trough_v = d, e, None, None
        elif trough_v is None or e < trough_v:
            trough_d, trough_v = d, e
    if peak_v is not None and trough_v is not None and trough_v < peak_v:
        eps.append({"peak": peak_d, "trough": trough_d, "recovered": None,
                    "depth_pct": round((peak_v - trough_v) / peak_v * 100, 2)})
    return sorted(eps, key=lambda x: -x["depth_pct"])[:top]


def time_in_market_pct(res: BacktestResult) -> float:
    if not res.equity_curve:
        return 0.0
    held = sum((t.exit_date - t.entry_date).days for t in res.round_trips)
    span = (res.equity_curve[-1][0] - res.equity_curve[0][0]).days or 1
    return round(min(held / span, 1.0) * 100, 1)


def analysis_lines(title: str, data: BacktestData, res: BacktestResult, start: date, end: date) -> list[str]:
    m = res.metrics()
    bh = buy_and_hold(data, start, end)
    lines = [
        f"## 손실 원인 분석 — {title}",
        "",
        f"- 전략: 수익률 {m['return_pct']}% · 최대 낙폭 {m['max_drawdown_pct']}% · 보유 기간 비중 "
        f"{time_in_market_pct(res)}%",
        f"- 같은 기간 매수 후 보유: 수익률 {bh['return_pct']}% · 최대 낙폭 {bh['max_drawdown_pct']}%",
        "",
        "| 연도 | 수익률 | 연중 최대 낙폭 | 왕복 거래 | 이익 거래 | 확정손익(원) |",
        "|---|---|---|---|---|---|",
    ]
    for y in yearly_breakdown(res):
        lines.append(f"| {y['year']} | {y['return_pct']}% | {y['max_drawdown_pct']}% | {y['trips']} | {y['wins']} | "
                     f"{y['pnl']:,} |")
    lines += ["", "| 청산 사유 | 횟수 | 손실 거래 | 손익 합계(원) |", "|---|---|---|---|"]
    for e in exit_reason_stats(res):
        lines.append(f"| {e['reason']} | {e['count']} | {e['losses']} | {e['pnl']:,} |")
    lines += ["", "가장 깊었던 낙폭 구간:", ""]
    for ep in drawdown_episodes(res):
        lines.append(f"- {ep['peak']} 고점 → {ep['trough']} 저점 −{ep['depth_pct']}% → "
                     f"{ep['recovered'] or '아직 회복 못 함'}")
    worst = sorted(res.round_trips, key=lambda t: t.pnl)[:5]
    if worst:
        lines += ["", "손실이 컸던 거래 5건:", ""]
        for t in worst:
            lines.append(f"- {t.entry_date} 매수 {t.entry_price:,} → {t.exit_date} 매도 {t.exit_price:,} "
                         f"({t.qty}주, {t.pnl:,}원, {t.exit_reason})")
    lines.append("")
    return lines


# ---------------------------------------------------------------- 개발 구간 파라미터 탐색

# v1.1.0 결정용: 방식(추세·돌파) × 시장 흐름 필터 × 한 번에 사는 비중
DEFAULT_GRID: dict[str, list[Any]] = {
    "entry.rule": ["trend", "breakout"],
    "entry.market_filter": [True, False],
    "sizing.max_position_pct": ["50", "70", "100"],
}


def apply_params(cfg: StrategyConfig, params: dict[str, Any]) -> StrategyConfig:
    """'section.field' 형태의 값을 전략 설정에 덮어쓴다(검증 포함)."""
    data = cfg.model_dump()
    for path, value in params.items():
        node = data
        parts = path.split(".")
        for p in parts[:-1]:
            node = node[p]
        if parts[-1] not in node:
            raise KeyError(f"알 수 없는 설정: {path}")
        node[parts[-1]] = value
    return StrategyConfig.model_validate(data)


@dataclass
class SweepRow:
    params: dict[str, Any]
    metrics: dict[str, Any]

    @property
    def passes(self) -> bool:
        return passes(self.metrics)


def run_sweep(
    data: BacktestData, base: StrategyConfig, risk: RiskConfig, *, grid: dict[str, list[Any]], start: date, end: date,
    commission_rate: Decimal,
) -> list[SweepRow]:
    import itertools

    keys = list(grid)
    rows = []
    for combo in itertools.product(*(grid[k] for k in keys)):
        params = dict(zip(keys, combo))
        try:
            cfg = apply_params(base, params)
        except ValueError:
            continue  # 예: ma_short ≥ ma_long 같은 조합은 건너뜀
        if cfg.trend.ma_short >= cfg.trend.ma_long:
            continue
        res = run_backtest(data, cfg, risk, start=start, end=end, commission_rate=commission_rate)
        rows.append(SweepRow(params, res.metrics()))
    # 기준 통과 우선, 그다음 낙폭 대비 수익(수익률 ÷ 최대 낙폭)이 큰 순
    rows.sort(key=lambda r: (not r.passes, -(r.metrics["return_pct"] / max(r.metrics["max_drawdown_pct"], 0.5))))
    return rows


def write_sweep_report(
    data: BacktestData, base: StrategyConfig, risk: RiskConfig, reports_dir: Path, *, commission_rate: Decimal,
    warmup: int = 260, start: date | None = None, grid: dict[str, list[Any]] | None = None,
) -> Path:
    """개발 구간에서만 조합을 비교한다. 검증 구간은 건드리지 않는다(잠금도 쓰지 않음)."""
    days = analysis_days(data, warmup, start)
    dev, val = split_periods(days)
    grid = grid or DEFAULT_GRID
    rows = run_sweep(data, base, risk, grid=grid, start=dev[0], end=dev[-1], commission_rate=commission_rate)
    bh = buy_and_hold(data, dev[0], dev[-1])
    lines = [
        f"# 개발 구간 파라미터 탐색 — 기준 전략 v{base.version}",
        "",
        f"- 생성: {datetime.now(KST).isoformat(timespec='seconds')}",
        f"- 개발 구간만 사용: {dev[0]} ~ {dev[-1]} ({len(dev)}일). 검증 구간({val[0]} ~ {val[-1]})은 평가하지 않음",
        f"- 데이터 시작일: {data_availability(data)}",
        f"- 같은 기간 매수 후 보유: 수익률 {bh['return_pct']}% · 최대 낙폭 {bh['max_drawdown_pct']}%",
        f"- 조합 {len(rows)}개 · 기준(손익 > 0, 최대 낙폭 < {PASS_MAX_MDD_PCT:.0f}%, 왕복 {PASS_MIN_TRIPS}회+) "
        f"통과 {sum(r.passes for r in rows)}개",
        "",
        "> 고르는 법: 1등 하나가 아니라 **이웃 조합들도 함께 괜찮은 영역**의 값을 고른다(과적합 방지).",
        "> 고른 값으로 `config\\strategy.toml`을 고치고 `version`을 올린 뒤 `scripts\\backtest.py`로 검증 구간을 **한 번** 평가한다.",
        "",
        "| 기준 | " + " | ".join(grid) + " | 수익률 | 최대 낙폭 | 왕복 | 승률 | PF |",
        "|---|" + "---|" * len(grid) + "---|---|---|---|---|",
    ]
    for r in rows:
        m = r.metrics
        lines.append(
            f"| {'✅' if r.passes else '·'} | " + " | ".join(str(r.params[k]) for k in grid)
            + f" | {m['return_pct']}% | {m['max_drawdown_pct']}% | {m['round_trips']} | "
            f"{m['win_rate'] if m['win_rate'] is not None else '-'} | {m['profit_factor'] or '-'} |"
        )
    out_dir = Path(reports_dir) / "backtest"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"sweep-{base.version}-{datetime.now(KST):%Y%m%d-%H%M}.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------- 하프 켈리 비교 (개발 구간)

KELLY_MULTIPLIERS = ("0.25", "0.5", "1.0")
KELLY_BANDS = ("10", "20", "30")


@dataclass
class KellyCompareRow:
    name: str
    metrics: dict[str, Any]
    is_kelly: bool = False

    @property
    def passes(self) -> bool:
        return passes(self.metrics)


def run_kelly_compare(
    data: BacktestData, base: StrategyConfig, risk: RiskConfig, *, start: date, end: date, commission_rate: Decimal,
    multipliers: tuple[str, ...] = KELLY_MULTIPLIERS, bands: tuple[str, ...] = KELLY_BANDS,
) -> list[KellyCompareRow]:
    """기존 성향 3종과 하프 켈리 성향(켈리 배수 × 허용 폭)을 같은 구간·같은 비용으로 돌린다.

    성향이 바꾸는 값(방식, 필터, 비중, 손실 한도)만 `base`·`risk` 위에 덮어쓴다. 그 밖의 값(이동평균 기간 등)은
    지금 설정 그대로다.
    """
    from toss_trader.profiles import PROFILES, configs_for

    rows = []
    for key, prof in PROFILES.items():
        cfg, prisk = configs_for(prof, base, risk)
        if not prof.paper_only:
            res = run_backtest(data, cfg, prisk, start=start, end=end, commission_rate=commission_rate)
            rows.append(KellyCompareRow(f"{prof.label} v{prof.version}", res.metrics()))
            continue
        for mult in multipliers:
            for band in bands:
                kcfg = apply_params(cfg, {"kelly.multiplier": mult, "rebalance.band_pct": band})
                res = run_backtest(data, kcfg, prisk, start=start, end=end, commission_rate=commission_rate)
                rows.append(KellyCompareRow(f"{prof.label} 배수 {mult} · 폭 {band}%", res.metrics(), True))
    return rows


def write_kelly_report(
    data: BacktestData, base: StrategyConfig, risk: RiskConfig, reports_dir: Path, *, commission_rate: Decimal,
    warmup: int = 260, start: date | None = None, notes: list[str] | None = None,
    multipliers: tuple[str, ...] = KELLY_MULTIPLIERS, bands: tuple[str, ...] = KELLY_BANDS,
) -> Path:
    """개발 구간에서만 비교한다. 검증 구간과 잠금 파일은 건드리지 않는다(`write_sweep_report`와 같은 원칙)."""
    days = analysis_days(data, warmup, start)
    dev, val = split_periods(days)
    rows = run_kelly_compare(data, base, risk, start=dev[0], end=dev[-1], commission_rate=commission_rate,
                             multipliers=multipliers, bands=bands)
    bh = buy_and_hold(data, dev[0], dev[-1])
    k = base.kelly
    lines = [
        "# 하프 켈리 + 리밸런싱 비교 — 개발 구간",
        "",
        f"- 생성: {datetime.now(KST).isoformat(timespec='seconds')}",
        f"- 대상: {data.symbol} · 수수료율 {commission_rate} · 초기금 {risk.initial_capital_krw:,}원 · "
        f"예비금 {risk.cash_reserve_krw:,}원",
        f"- 개발 구간만 사용: {dev[0]} ~ {dev[-1]} ({len(dev)}일). 검증 구간({val[0]} ~ {val[-1]})은 평가하지 않음",
        f"- 데이터 시작일: {data_availability(data)}",
        f"- 같은 기간 매수 후 보유: 수익률 {bh['return_pct']}% · 최대 낙폭 {bh['max_drawdown_pct']}%",
        f"- 켈리 설정: 평균 창 {k.mean_window_days}일 · 분산 창 {k.var_window_days}일 · 최소 표본 {k.min_samples} · "
        f"무위험 연 {k.risk_free_pct}% · 축소 {k.shrinkage} · 연 초과수익 상한 {k.max_excess_return_pct}% · "
        f"비중 상한 {min(k.max_weight_pct, base.sizing.max_position_pct)}% · 최소 간격 {base.rebalance.min_interval_days}일 · "
        f"최소 거래 {base.rebalance.min_trade_krw:,}원",
        "- 판단은 종가 근사 + 슬리피지 1틱, 뉴스(V1)는 제외, 손실 한도 중지는 미적용(발동일 수만 집계)",
        *(f"- {n}" for n in notes or []),
        "",
        "> 읽는 법: 켈리 비중은 신호의 우위를 만들지 않는다. 같은 매수 조건(안정형)에서 **얼마나 실을지**만 바꾼다.",
        "> 그래서 안정형 줄과 비교해 최대 낙폭이 줄었는지, 그 대가로 수익률이 얼마나 줄었는지를 본다.",
        "> 평균 비중이 낮으면 낙폭이 준 것은 덜 실었기 때문이다. 주문 수와 수수료가 늘었는지도 함께 본다.",
        f"> 기준: 손익 > 0, 최대 낙폭 < {PASS_MAX_MDD_PCT:.0f}%, 왕복 {PASS_MIN_TRIPS}회 이상(켈리 줄은 매도 1번 = 왕복 1건).",
        "> 한 칸만 좋은 값이 아니라 **이웃 칸도 함께 괜찮은** 배수·폭을 고른다. 고른 값은 `config\\strategy.toml`의",
        "> `[kelly] multiplier`, `[rebalance] band_pct`에 적고 `scripts\\backtest.py --start auto`로 검증 구간을 **한 번** 평가한다.",
        "",
        "| 기준 | 설정 | 수익률 | 최대 낙폭 | 왕복 | 주문 수 | 수수료(원) | 평균 비중 | 보유일 비중 | 낙폭 중지일 |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        m = r.metrics
        lines.append(
            f"| {'✅' if r.passes else '·'} | {r.name} | {m['return_pct']}% | {m['max_drawdown_pct']}% | "
            f"{m['round_trips']} | {m['orders']} | {m['total_costs']:,} | {m['avg_weight_pct']}% | "
            f"{m['exposure_pct']}% | {m['drawdown_halt_days']} |"
        )
    out_dir = Path(reports_dir) / "backtest"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"kelly-{base.version}-{datetime.now(KST):%Y%m%d-%H%M}.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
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


def build_us_proxy(spy: list[Bar], qqq: list[Bar] | None, ndx_krw: list[Bar] | None,
                   kr_dates: list[date]) -> tuple[list[Bar], bool]:
    """국내 상장 미국 S&P500 ETF의 상장 전 대리 지표: 한국 거래일 d마다 직전 미국 거래일의 SPY 시세 × 환율.

    과거 환율은 원화로 거래된 미국나스닥100 ETF(133690) ÷ QQQ(직전 미국 거래일) 비율로 추정한다(상수배는
    splice_proxy가 상장일 가격으로 맞춘다). 133690·QQQ가 없으면 환율 없이 SPY만 쓴다(두 번째 값 False).
    """
    s_dates = [b.date for b in spy]
    q_dates = [b.date for b in qqq or []]
    n_map = {b.date: b for b in ndx_krw or []}
    use_fx = bool(qqq and ndx_krw)
    out: list[Bar] = []
    for d in kr_dates:
        i = bisect.bisect_left(s_dates, d) - 1  # d보다 이른 마지막 미국 거래일
        if i < 0:
            continue
        s = spy[i]
        ratio = Decimal(1)
        if use_fx:
            n = n_map.get(d)
            j = bisect.bisect_left(q_dates, d) - 1
            if n is None or j < 0 or qqq[j].close == 0:  # type: ignore[index]
                continue
            ratio = n.close / qqq[j].close  # type: ignore[index]
        out.append(Bar(d, s.open * ratio, s.high * ratio, s.low * ratio, s.close * ratio))
    return out, use_fx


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
