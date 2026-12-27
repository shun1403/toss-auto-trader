"""시장 흐름 지표 계산 (계획서 6.3·6.4, Task 6). 매 거래일 14:30 실행.

판단 시점에 알 수 없었던 데이터는 쓰지 않는다: 일봉·수급은 **오늘 이전(D-1까지)** 행만 쓴다.
ETF 이동평균도 D-1 종가 기준이며, 15:00 판단에서 현재가와 비교한다.

결과는 `market_snapshots` 테이블과 `state/insights/market-YYYYMMDD.json`에
원값·기준값·통과 여부·데이터 시각과 함께 저장한다.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from toss_trader.config import StrategyConfig
from toss_trader.insights.reader import write_insight
from toss_trader.ledger import Ledger
from toss_trader.logsetup import get_logger
from toss_trader.sizing import return_stats

log = get_logger(__name__)
KST = ZoneInfo("Asia/Seoul")
ANNUALIZATION = math.sqrt(252)


@dataclass(frozen=True)
class DailyBar:
    date: date
    close: Decimal
    high: Decimal | None = None
    low: Decimal | None = None


@dataclass(frozen=True)
class FlowDay:
    """KOSPI 외국인+기관 순매수 금액(원)."""

    date: date
    net_krw: int


@dataclass(frozen=True)
class MarketInputs:
    today: date
    etf: list[DailyBar]
    kospi: list[DailyBar]
    flows: list[FlowDay]
    spy: list[DailyBar]
    usdkrw_history: list[tuple[date, Decimal]]  # 이전 거래일들의 14:30 환율 (오늘 제외)
    usdkrw_now: Decimal | None


@dataclass(frozen=True)
class IndicatorResult:
    name: str
    status: str  # active | shadow
    value: Any
    threshold: Any
    passed: bool | None  # None = 데이터 부족 → 근거 "실패"
    data_time: str | None
    detail: str = ""


@dataclass(frozen=True)
class MarketSnapshot:
    date: date
    generated_at: datetime
    items: dict[str, IndicatorResult]
    etf_last_close: Decimal | None
    etf_ma20: Decimal | None
    etf_ma60: Decimal | None
    input_hash: str
    etf_high_entry: Decimal | None = None  # 직전 N일 최고가(돌파 매매 매수선)
    etf_low_exit: Decimal | None = None  # 직전 M일 최저가(돌파 매매 매도선)
    extra: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            "date": self.date.isoformat(),
            "generated_at": self.generated_at.isoformat(),
            "input_hash": self.input_hash,
            "etf_last_close": _s(self.etf_last_close),
            "etf_ma20": _s(self.etf_ma20),
            "etf_ma60": _s(self.etf_ma60),
            "etf_high_entry": _s(self.etf_high_entry),
            "etf_low_exit": _s(self.etf_low_exit),
            "items": {k: {kk: _s(vv) for kk, vv in asdict(v).items()} for k, v in self.items.items()},
            "extra": {k: _s(v) for k, v in self.extra.items()},
        }


def _s(v: Any) -> Any:
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, float):
        return round(v, 6)
    return v


# ---------------------------------------------------------------- 통계


def moving_average(values: list[Decimal], window: int) -> Decimal | None:
    if len(values) < window or window <= 0:
        return None
    return sum(values[-window:], Decimal(0)) / window


def percentile(values: list[float], p: float) -> float | None:
    """선형 보간 분위수(numpy 기본값과 같음)."""
    if not values:
        return None
    xs = sorted(values)
    k = (len(xs) - 1) * p / 100
    lo, hi = math.floor(k), math.ceil(k)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def realized_vol(closes: list[Decimal], window: int) -> float | None:
    """최근 `window`개 로그수익률의 표본표준편차 × √252."""
    if len(closes) < window + 1:
        return None
    rets = [math.log(float(closes[i]) / float(closes[i - 1])) for i in range(len(closes) - window, len(closes))]
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    return math.sqrt(var) * ANNUALIZATION


def _before(bars: list[DailyBar], today: date) -> list[DailyBar]:
    return sorted((b for b in bars if b.date < today), key=lambda b: b.date)


# ---------------------------------------------------------------- 계산


def compute_snapshot(inp: MarketInputs, cfg: StrategyConfig, *, generated_at: datetime) -> MarketSnapshot:
    m = cfg.market
    etf = _before(inp.etf, inp.today)
    kospi = _before(inp.kospi, inp.today)
    spy = _before(inp.spy, inp.today)
    flows = sorted((f for f in inp.flows if f.date < inp.today), key=lambda f: f.date)
    etf_closes = [b.close for b in etf]
    items: dict[str, IndicatorResult] = {}

    # ① KOSPI 국면: 종가(D-1) > MA60
    ma = moving_average([b.close for b in kospi], m.kospi_regime.ma)
    last = kospi[-1].close if kospi else None
    items["kospi_regime"] = IndicatorResult(
        "kospi_regime", m.kospi_regime.status, last, ma,
        None if ma is None or last is None else last > ma,
        kospi[-1].date.isoformat() if kospi else None,
    )

    # ② 수급: 외국인+기관 5일 합 > 과거 1년 5일 합 분포의 하위 10%
    w, lb = m.flow.window_days, m.flow.lookback_days
    sums = [sum(f.net_krw for f in flows[i - w + 1 : i + 1]) for i in range(w - 1, len(flows))][-lb:]
    p10 = percentile([float(s) for s in sums], float(m.flow.min_percentile))
    cur = sums[-1] if sums else None
    enough = len(sums) >= lb // 2
    items["flow"] = IndicatorResult(
        "flow", m.flow.status, cur, None if p10 is None else round(p10),
        None if cur is None or p10 is None or not enough else cur > p10,
        flows[-1].date.isoformat() if flows else None,
        f"표본 {len(sums)}개",
    )

    # ③ 해외: 전일 SPY 등락률 > −2.0%
    ret = None
    if len(spy) >= 2:
        ret = ((spy[-1].close / spy[-2].close) - 1) * 100
    items["overseas"] = IndicatorResult(
        "overseas", m.overseas.status, None if ret is None else ret.quantize(Decimal("0.0001")),
        m.overseas.min_return_pct, None if ret is None else ret > m.overseas.min_return_pct,
        spy[-1].date.isoformat() if spy else None, m.overseas.symbol,
    )

    # ④ 환율: USD/KRW 5일 상승률 < +1.5%
    hist = sorted((h for h in inp.usdkrw_history if h[0] < inp.today), key=lambda h: h[0])
    fx_rise = None
    if inp.usdkrw_now is not None and len(hist) >= m.fx.window_days:
        base = hist[-m.fx.window_days][1]
        fx_rise = ((inp.usdkrw_now / base) - 1) * 100
    items["fx"] = IndicatorResult(
        "fx", m.fx.status, None if fx_rise is None else fx_rise.quantize(Decimal("0.0001")),
        m.fx.max_rise_pct, None if fx_rise is None else fx_rise < m.fx.max_rise_pct,
        generated_at.isoformat() if inp.usdkrw_now is not None else None,
        f"이력 {len(hist)}일 (활성화 기준 {m.fx.min_history_days}일)",
    )

    # ⑤ 변동성: ETF 20일 실현변동성 < 과거 1년 분포 상위 10%
    vw, vlb = m.volatility.window_days, m.volatility.lookback_days
    vols = [v for i in range(vw + 1, len(etf_closes) + 1) if (v := realized_vol(etf_closes[:i], vw)) is not None]
    vols = vols[-vlb:]
    vol_now = vols[-1] if vols else None
    vol_p = percentile(vols, float(m.volatility.max_percentile))
    items["volatility"] = IndicatorResult(
        "volatility", m.volatility.status, vol_now, vol_p,
        None if vol_now is None or vol_p is None or len(vols) < vlb // 2 else vol_now < vol_p,
        etf[-1].date.isoformat() if etf else None,
        f"표본 {len(vols)}개",
    )

    extra: dict[str, Any] = {"usdkrw": inp.usdkrw_now}
    if cfg.sizing.mode == "half_kelly":  # 켈리 비중 입력: D-1까지의 종가만 쓴다(etf는 위에서 오늘 이전으로 걸렀다)
        extra["kelly"] = return_stats(etf_closes, cfg.kelly, as_of=etf[-1].date if etf else None).to_json()

    return MarketSnapshot(
        date=inp.today,
        generated_at=generated_at,
        items=items,
        etf_last_close=etf_closes[-1] if etf_closes else None,
        etf_ma20=moving_average(etf_closes, cfg.trend.ma_short),
        etf_ma60=moving_average(etf_closes, cfg.trend.ma_long),
        input_hash=_hash_inputs(inp),
        etf_high_entry=_extreme([b.high for b in etf], cfg.entry.breakout_high_days, max),
        etf_low_exit=_extreme([b.low for b in etf], cfg.entry.breakout_exit_low_days, min),
        extra=extra,
    )


def _extreme(values: list[Decimal | None], n: int, fn) -> Decimal | None:
    """직전 n개(오늘 제외 — etf는 이미 D-1까지) 값의 최대·최소. 고가·저가가 빠진 날이 있으면 None."""
    last = values[-n:]
    if len(last) < n or any(v is None for v in last):
        return None
    return fn(last)


def _hash_inputs(inp: MarketInputs) -> str:
    payload = json.dumps(asdict(inp), default=str, sort_keys=True).encode()
    return hashlib.sha256(payload).hexdigest()[:16]


# ---------------------------------------------------------------- 저장


def save_snapshot(snap: MarketSnapshot, ledger: Ledger, insights_dir: Path) -> Path:
    data = snap.to_json()
    it = snap.items
    ledger.conn.execute(
        "INSERT INTO market_snapshots(date, kospi, kospi_ma60, flow_5d, flow_p10, spy_ret, usdkrw, vol20, vol_p90, "
        "raw_json) VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(date) DO UPDATE SET kospi=excluded.kospi, "
        "kospi_ma60=excluded.kospi_ma60, flow_5d=excluded.flow_5d, flow_p10=excluded.flow_p10, "
        "spy_ret=excluded.spy_ret, usdkrw=excluded.usdkrw, vol20=excluded.vol20, vol_p90=excluded.vol_p90, "
        "raw_json=excluded.raw_json",
        (
            snap.date.isoformat(),
            *(None if v is None else str(_s(v)) for v in (
                it["kospi_regime"].value, it["kospi_regime"].threshold, it["flow"].value, it["flow"].threshold,
                it["overseas"].value, snap.extra.get("usdkrw"), it["volatility"].value, it["volatility"].threshold,
            )),
            json.dumps(data, ensure_ascii=False),
        ),
    )
    return write_insight(insights_dir, "market", snap.date, data)


def usdkrw_history(ledger: Ledger, today: date, limit: int = 90) -> list[tuple[date, Decimal]]:
    rows = ledger.conn.execute(
        "SELECT date, usdkrw FROM market_snapshots WHERE date < ? AND usdkrw IS NOT NULL ORDER BY date DESC LIMIT ?",
        (today.isoformat(), limit),
    ).fetchall()
    return sorted((date.fromisoformat(d), Decimal(r)) for d, r in rows)


# ---------------------------------------------------------------- API 수집


async def fetch_daily_bars(fetch_page, count: int) -> list[DailyBar]:
    """`fetch_page(before) -> CandlePage`를 nextBefore로 페이징해 일봉 `count`개를 모은다."""
    out: dict[date, DailyBar] = {}
    before = None
    while len(out) < count:
        page = await fetch_page(before)
        for c in page.candles:
            d = c.time.date() if isinstance(c.time, datetime) else c.time
            out[d] = DailyBar(d, Decimal(c.close), Decimal(c.high), Decimal(c.low))
        if not page.next_before or not page.candles or page.next_before == before:
            break
        before = page.next_before
    return sorted(out.values(), key=lambda b: b.date)[-count:]


FLOW_PAGE = 100  # investor-trading count 최대값


def _net(side: Any) -> Decimal | None:
    if not isinstance(side, dict) or side.get("buyAmount") is None or side.get("sellAmount") is None:
        return None
    return Decimal(str(side["buyAmount"])) - Decimal(str(side["sellAmount"]))


def parse_flow_rows(rows: list[dict[str, Any]]) -> list[FlowDay]:
    """records[{date, foreigner:{buyAmount, sellAmount}, institution:{...}}] → 외국인+기관 순매수."""
    out = []
    for r in rows:
        foreign, inst = _net(r.get("foreigner")), _net(r.get("institution"))
        if r.get("date") is None or foreign is None or inst is None:
            continue
        out.append(FlowDay(date.fromisoformat(str(r["date"])[:10]), int(foreign + inst)))
    return sorted(out, key=lambda f: f.date)


async def fetch_flows(fetch_page, count: int) -> list[FlowDay]:
    """`fetch_page(until) -> {records, nextUntil}`를 nextUntil로 페이징해 수급 `count`일을 모은다."""
    out: dict[date, FlowDay] = {}
    until = None
    while len(out) < count:
        page = await fetch_page(until) or {}
        rows = page.get("records") or []
        for f in parse_flow_rows(rows):
            out[f.date] = f
        nxt = page.get("nextUntil")
        if not nxt or not rows or nxt == until:
            break
        until = nxt
    return sorted(out.values(), key=lambda f: f.date)[-count:]


async def fetch_inputs(client: Any, ledger: Ledger, today: date, etf_symbol: str, cfg: StrategyConfig) -> MarketInputs:
    lookback = max(cfg.market.flow.lookback_days, cfg.market.volatility.lookback_days) + 30
    if cfg.sizing.mode == "half_kelly":  # 켈리 평균 추정 창만큼의 수익률(종가 +1개)이 필요하다
        lookback = max(lookback, cfg.kelly.mean_window_days + 30)
    etf = await fetch_daily_bars(lambda b: client.get_candles(etf_symbol, "1d", before=b), lookback)
    kospi = await fetch_daily_bars(lambda b: client.get_market_indicator_candles("KOSPI", "1d", before=b), lookback)
    spy = await fetch_daily_bars(lambda b: client.get_candles(cfg.market.overseas.symbol, "1d", before=b), 5)
    flows = await fetch_flows(
        lambda u: client.get_market_investor_trading("KOSPI", interval="1d", count=FLOW_PAGE, until=u), lookback)
    try:
        fx = (await client.get_exchange_rate()).rate
    except Exception as e:  # 환율은 shadow라 실패해도 나머지는 계속
        log.warning("fx_fetch_failed", error=type(e).__name__)
        fx = None
    return MarketInputs(today, etf, kospi, flows, spy, usdkrw_history(ledger, today), fx)


PROXY_SYMBOL = "069500"  # KODEX 200 (장기 이력 대리 지표, 매매 대상 아님)
FORECAST_HISTORY = 1001


async def prepare_forecast_input(client: Any, inputs: MarketInputs, config: Any, config_dir: Path, today: date) -> Path:
    from toss_trader.insights.events import load_events, option_expiry
    from toss_trader.insights.forecast_input import build_forecast_input, write_forecast_input

    symbol = config.risk.whitelist[0]
    etf = await fetch_daily_bars(lambda b: client.get_candles(symbol, "1d", before=b), FORECAST_HISTORY)
    proxy = await fetch_daily_bars(lambda b: client.get_candles(PROXY_SYMBOL, "1d", before=b), FORECAST_HISTORY)
    kospi = await fetch_daily_bars(
        lambda b: client.get_market_indicator_candles("KOSPI", "1d", before=b), FORECAST_HISTORY
    )
    cal = load_events(config_dir / "events.toml")
    event_dates = {e.date for e in cal.events if e.block_new_buy}
    for y, m in {(d.year, d.month) for d in (b.date for b in etf)} | {(today.year, today.month)}:
        if m in (3, 6, 9, 12):
            event_dates.add(option_expiry(y, m))
    payload = build_forecast_input(
        today=today, symbol=symbol, etf=etf, proxy=proxy, kospi=kospi, flows=inputs.flows,
        event_dates=event_dates, holidays=set(), horizon=config.strategy.forecast.horizon_days,
        generated_at=datetime.now(KST),
    )
    return write_forecast_input(config.app.paths.insights_dir, payload)


async def _main(argv: list[str] | None = None) -> int:
    from toss_trader.config import load_config, load_secrets
    from toss_trader.logsetup import configure_logging
    from toss_trader.runtime import open_runtime

    p = argparse.ArgumentParser(prog="market_job")
    p.add_argument("--config-dir", default="config")
    args = p.parse_args(argv)
    config = load_config(args.config_dir)
    paths = config.app.paths
    configure_logging(log_file=paths.logs_dir / "market_job.log")
    secrets = load_secrets()
    now = datetime.now(KST)
    ledger = Ledger.open(paths.db_path)
    try:
        async with open_runtime(config, secrets) as rt:
            inputs = await fetch_inputs(rt.client, ledger, now.date(), config.risk.whitelist[0], config.strategy)
            snap = compute_snapshot(inputs, config.strategy, generated_at=datetime.now(KST))
            path = save_snapshot(snap, ledger, paths.insights_dir)
            log.info("market_job_done", path=str(path),
                     passed={k: v.passed for k, v in snap.items.items()})
            try:  # 예측 입력 실패는 L3만 "실패"로 만들 뿐, 시장 지표 저장에는 영향 없음
                await prepare_forecast_input(rt.client, inputs, config, Path(args.config_dir), now.date())
            except Exception as e:
                ledger.log_event("WARN", "FORECAST_INPUT_FAILED", f"{type(e).__name__}: {e}")
                log.warning("forecast_input_failed", error=f"{type(e).__name__}: {e}")
        return 0
    except Exception as e:
        ledger.log_event("ERROR", "MARKET_JOB_FAILED", f"{type(e).__name__}: {e}")
        log.exception("market_job_failed")
        return 1
    finally:
        ledger.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
