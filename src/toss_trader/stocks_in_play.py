"""거래가 몰린 미국 주식만 고르는 5분 시가 범위 돌파 백테스트(`scripts/backtest.py --stocks-in-play`).

근거: Zarattini·Barbon·Aziz(2024) "A Profitable Day Trading Strategy For The U.S. Equity Market" — 장 시작 5분
거래량이 평소(최근 14일 같은 5분 평균)보다 많은 'Stocks in Play'에서만 5분 시가 범위 돌파를 하면 수익이 났다고
보고(백테스트). 재현 중에는 장 시작 직후 미끄러짐 때문에 실전에서 크게 나빠졌다는 보고, 지수 상품에서는 비용 후
0이라는 보고가 있다.

우리 조건에 맞춘 규칙(숫자 고정)
- 후보: `US_UNIVERSE`(거래 많은 미국 주식 약 30개). 시가 5달러 이상
- 매일: 상대 거래량(오늘 첫 5분 ÷ 최근 14일 첫 5분 평균) ≥ 1인 종목 중 상위 `TOP_N`(5)개를 고른다
- 그중 첫 5분이 양봉인 종목만(공매도 불가) 5분 최고가를 넘으면 매수(시장가, 금액 주문)
- 손절: 매수가 − 최근 14일 평균 하루 변동폭(ATR)의 10%. 뉴욕 15:00에 청산(소수점 주문 접수 마감)
- 자금: 평가자산의 80%를 `TOP_N` 칸에 똑같이 나눠 소수점 수량으로(쓰지 않은 칸은 현금). 수익은 복리
- 비용: 수수료(기본 0.1%) + 미끄러짐(기본 5bp — 장 시작 직후라 일반 단타보다 크게), 사고팔 때마다
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from toss_trader.backtest import split_periods
from toss_trader.us_intraday import FLAT_BY, LAST_ENTRY, UsBar, UsResult, us_days

KST = ZoneInfo("Asia/Seoul")
US_UNIVERSE = ("AAPL", "MSFT", "NVDA", "TSLA", "AMD", "AMZN", "META", "GOOGL", "NFLX", "AVGO", "PLTR", "COIN",
               "MSTR", "SMCI", "MU", "INTC", "BA", "UBER", "SHOP", "SOFI", "HOOD", "ARM", "ORCL", "CRM", "PYPL",
               "DIS", "NKE", "JPM", "RIVN", "MARA")
TOP_N = 5
LOOKBACK = 14
ATR_STOP = 0.10
RANGE_END = time(9, 35)
INVEST = 0.8


@dataclass(frozen=True)
class Pick:
    symbol: str
    rv: float  # 상대 거래량
    up: bool  # 첫 5분 양봉
    or_high: float
    atr: float


def _first5(bars: list[UsBar]) -> list[UsBar]:
    return [b for b in bars if b.at.time() < RANGE_END]


def daily_stats(days: dict[date, list[UsBar]]) -> dict[date, tuple[float, float]]:
    """날짜 → (첫 5분 거래량, 그날 진폭 TR). TR은 전날 종가를 반영한 실제 변동폭."""
    out: dict[date, tuple[float, float]] = {}
    prev_close = None
    for d in sorted(days):
        bars = days[d]
        hi, lo = max(b.high for b in bars), min(b.low for b in bars)
        tr = hi - lo if prev_close is None else max(hi, prev_close) - min(lo, prev_close)
        out[d] = (sum(b.volume for b in _first5(bars)), tr)
        prev_close = bars[-1].close
    return out


def picks_for(d: date, data: dict[str, dict[date, list[UsBar]]],
              stats: dict[str, dict[date, tuple[float, float]]]) -> list[Pick]:
    """그날 고를 종목(상대 거래량 상위 TOP_N, 상대 거래량 ≥ 1). 오늘 첫 5분까지의 데이터만 쓴다."""
    cands = []
    for sym, days in data.items():
        bars = days.get(d)
        if not bars:
            continue
        hist = [x for x in sorted(stats[sym]) if x < d][-LOOKBACK:]
        f5 = _first5(bars)
        if len(hist) < LOOKBACK or len(f5) < 4 or f5[0].open < 5:
            continue
        avg = sum(stats[sym][x][0] for x in hist) / LOOKBACK
        if avg <= 0:
            continue
        rv = stats[sym][d][0] / avg
        if rv >= 1:
            atr = sum(stats[sym][x][1] for x in hist) / LOOKBACK
            cands.append(Pick(sym, rv, f5[-1].close > f5[0].open, max(b.high for b in f5), atr))
    return sorted(cands, key=lambda p: -p.rv)[:TOP_N]


def run_sip(data_bars: dict[str, list[UsBar]], *, commission: float, slippage_bps: float,
            start: date | None = None, end: date | None = None) -> tuple[UsResult, dict[str, int]]:
    data = {s: us_days(b) for s, b in data_bars.items()}
    stats = {s: daily_stats(d) for s, d in data.items()}
    slip = slippage_bps / 10_000
    res, equity, traded = UsResult(), 1.0, {}
    for d in sorted({x for days in data.values() for x in days}):
        if (start and d < start) or (end and d > end):
            continue
        day_ret = 0.0
        for p in picks_for(d, data, stats):
            if not p.up:
                continue  # 음봉이면 공매도 자리 → 매수만 하는 우리는 그 칸을 쉼
            held = stop = None
            for b in data[p.symbol][d]:
                t = b.at.time()
                if t < RANGE_END:
                    continue
                if held is None:
                    if t < LAST_ENTRY and b.high > p.or_high:
                        raw = max(b.open, p.or_high)
                        held, stop = raw * (1 + slip), raw - ATR_STOP * p.atr
                    continue
                exit_px = None
                if b.low < stop:
                    exit_px = min(b.open, stop)
                elif t >= FLAT_BY:
                    exit_px = b.open
                if exit_px is not None:
                    break
            else:
                exit_px = data[p.symbol][d][-1].close if held is not None else None
            if held is None or exit_px is None:
                continue
            r = (exit_px * (1 - slip) * (1 - commission)) / (held * (1 + commission)) - 1
            res.trades.append(r)
            day_ret += INVEST / TOP_N * r
            traded[p.symbol] = traded.get(p.symbol, 0) + 1
        equity *= 1 + day_ret
        res.equity.append((d, equity))
    return res, traded


def _hold_equal(data_bars: dict[str, list[UsBar]], start: date, end: date) -> float:
    rets = []
    for bars in data_bars.values():
        days = us_days(bars)
        ds = [d for d in sorted(days) if start <= d <= end]
        if ds:
            rets.append(days[ds[-1]][-1].close / days[ds[0]][0].open - 1)
    return round(sum(rets) / len(rets) * 100, 2) if rets else 0.0


def _cell(r: UsResult) -> str:
    m = r.metrics()
    wr = f"{m['win_rate'] * 100:.0f}%" if m["win_rate"] is not None else "-"
    pf = m["profit_factor"] if m["profit_factor"] is not None else "-"
    return f"{m['return_pct']:+.1f}% / {m['max_drawdown_pct']:.1f}% / {m['trades']}회 / 승률 {wr} / PF {pf}"


def write_sip_report(data_bars: dict[str, list[UsBar]], reports_dir: Path, *, commission: float,
                     slippage_bps: float) -> Path:
    missing_vol = [s for s, b in data_bars.items() if not any(x.volume for x in b)]
    usable = {s: b for s, b in data_bars.items() if s not in missing_vol}
    all_days = sorted({b.at.astimezone(ZoneInfo("America/New_York")).date() for bars in usable.values() for b in bars})
    if len(usable) < 2 or len(all_days) < 40:
        raise ValueError("거래량이 있는 종목·기간이 부족하다(backfill.py --minutes us-universe로 다시 받기)")
    dev, val = split_periods(all_days)
    lines = [
        "# 거래 몰린 미국 주식 5분 시가 범위 돌파 (Stocks in Play)",
        "",
        f"- 생성: {datetime.now(KST).isoformat(timespec='seconds')}",
        "- 근거: Zarattini·Barbon·Aziz(2024). 우리 조건: 매수만, 매일 상대 거래량 상위 5개, 시장가(금액 주문), 15:00 청산",
        f"- 종목 {len(usable)}개: {', '.join(usable)}" + (f" · 거래량 없어 제외: {', '.join(missing_vol)}" if missing_vol else ""),
        f"- 개발 {dev[0]} ~ {dev[-1]} / 검증 {val[0]} ~ {val[-1]}",
        f"- 비용: 수수료 {commission * 100:.3f}% + 미끄러짐 {slippage_bps:g}bp, 사고팔 때마다. 환전·양도세 제외",
        "- **통과**: 개발·검증 두 구간 모두 수익 + 개발 구간 거래 20회 이상",
        "",
        "| 조건 | 개발 구간 (수익률 / 최대 낙폭 / 거래 / 승률 / PF) | 검증 구간 | 통과 |",
        "|---|---|---|---|",
    ]
    rows = {}
    for label, c, s in (("실제 비용", commission, slippage_bps), ("참고: 비용 0 (이길 힘이 있는지 진단)", 0.0, 0.0)):
        dv, traded = run_sip(usable, commission=c, slippage_bps=s, start=dev[0], end=dev[-1])
        vl, _ = run_sip(usable, commission=c, slippage_bps=s, start=val[0], end=val[-1])
        rows[label] = (dv, vl, traded)
        ok = dv.metrics()["return_pct"] > 0 and vl.metrics()["return_pct"] > 0 and len(dv.trades) >= 20
        mark = ("✅" if ok else "✕") if label == "실제 비용" else ""
        lines.append(f"| {label} | {_cell(dv)} | {_cell(vl)} | {mark} |")
    lines.append(f"| 참고: 종목 똑같이 나눠 그냥 보유 | {_hold_equal(usable, dev[0], dev[-1]):+.1f}% "
                 f"| {_hold_equal(usable, val[0], val[-1]):+.1f}% | |")
    dv, vl, traded = rows["실제 비용"]
    top = sorted(traded.items(), key=lambda kv: -kv[1])[:10]
    passed = dv.metrics()["return_pct"] > 0 and vl.metrics()["return_pct"] > 0 and len(dv.trades) >= 20
    lines += [
        "",
        f"- 개발 구간에 자주 매수한 종목: {', '.join(f'{s} {n}회' for s, n in top) or '-'}",
        "",
        "## 결론",
        "",
        "- **통과**: 실거래로 옮기기 전 페이퍼로 확인할 후보" if passed else "- **통과하지 못했다.**",
        "- '비용 0'에서도 손실이면 규칙 자체에 이길 힘이 없다. '비용 0'에서만 수익이면 비용(수수료·미끄러짐) 때문에 못 먹는 것이다.",
        "- 이 결과를 보고 숫자를 바꿔 다시 돌리면 과거에만 맞춘 규칙을 고르게 된다.",
        "",
    ]
    out = Path(reports_dir) / "backtest"
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"stocks-in-play-{datetime.now(KST):%Y%m%d-%H%M}.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path
