"""국내 ETF 여러 개를 매일 오가는 단타 백테스트(`scripts/backtest.py --kr-etf-rotation`). 실제 트레이더는 바꾸지 않는다.

미국 'Stocks in Play' 시험(Zarattini·Barbon·Aziz 2024)에서 규칙 자체는 비용 전 거래당 약 +0.1%의 힘이 있었지만,
토스 미장 비용(수수료 0.1% × 2 + 시장가)에 막혔다. 국내 주식형 ETF는 매매차익 비과세·수수료 0.015%·지정가라
왕복 비용이 훨씬 작으므로 같은 규칙을 국내 ETF 묶음에서 시험한다.

후보 묶음: 토스 섹터 분류의 섹터별 관련 ETF(시가총액 큰 순) 중 국내 주식형만(레버리지·인버스·채권·해외·원자재·
커버드콜 제외) 거래대금 상위 `UNIVERSE_SIZE`개 → `data/kr_etf_universe.csv` (backfill.py --minutes kr-etf-universe)

규칙(숫자 고정, 매수만)
- 매일 상대 거래량(오늘 09:00~09:04 거래량 ÷ 최근 14일 같은 5분 평균) ≥ 1인 ETF 중 상위 `TOP_N`(3)개
- 그중 첫 5분이 양봉인 것만, 5분 최고가를 넘으면 매수(최고가·시가 중 높은 값 + 1틱, 바로 체결될 지정가)
- 손절: 매수가 − 최근 14일 ATR의 10%(−1틱). 15:10 청산, 14:30 이후 신규 없음, 다음 날로 넘기지 않음
- 자금: 아침 평가자산의 80%를 `TOP_N`칸에 나눠 정수 주. 한 칸 돈으로 1주를 못 사면 그 칸은 쉼
"""

from __future__ import annotations

import csv
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from toss_trader.backtest import BacktestResult, RoundTrip, split_periods
from toss_trader.config import RiskConfig
from toss_trader.intraday import MinuteBar, by_day
from toss_trader.money import estimate_commission, round_to_tick, tick_size

KST = ZoneInfo("Asia/Seoul")
UNIVERSE_SIZE = 40
TOP_N = 3
LOOKBACK = 14
ATR_STOP = 0.10
RANGE_END = time(9, 5)
LAST_ENTRY = time(14, 30)
FLAT_BY = time(15, 10)
INVEST = 0.8
EXCLUDE_WORDS = ("레버리지", "인버스", "2X", "3X", "선물", "채권", "국채", "국고채", "통안", "회사채", "크레딧", "금리", "CD", "KOFR", "머니마켓", "단기",
                 "TDF", "커버드콜", "미국", "글로벌", "차이나", "중국", "일본", "인도", "베트남", "유로", "나스닥",
                 "S&P", "골드", "금현물", "원유", "달러", "엔화", "리츠", "부동산", "혼합")


def is_domestic_equity(name: str) -> bool:
    """이름으로 국내 주식형만 남긴다(비과세·국내 장 시간에 움직이는 것). 레버리지·인버스·채권·해외·원자재 제외."""
    return not any(w.lower() in name.lower() for w in EXCLUDE_WORDS)


async def build_universe(client: Any, size: int = UNIVERSE_SIZE, per_sector: int = 3) -> list[tuple[str, str]]:
    """토스 섹터별 관련 ETF → 국내 주식형만 → 오늘 거래대금 상위 `size`개."""
    seen: dict[str, str] = {}
    for s in await client.get_sectors("KR"):
        if s.get("depth") not in (0, 1):
            continue
        for e in (await client.get_sector_etfs(str(s["sectorId"]), "KR"))[:per_sector]:
            sym, name = str(e.get("symbol")), str(e.get("name") or "")
            if sym and sym not in seen and is_domestic_equity(name):
                seen[sym] = name
    values: dict[str, int] = {}
    syms = list(seen)
    for i in range(0, len(syms), 20):
        for p in await client.get_prices(syms[i:i + 20]):
            values[p.symbol] = p.traded_value or 0
    ranked = sorted(syms, key=lambda s: -values.get(s, 0))[:size]
    return [(s, seen[s]) for s in ranked]


def save_universe(path: Path, rows: list[tuple[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["symbol", "name"])
        w.writerows(rows)


def load_universe(path: Path) -> list[tuple[str, str]]:
    with path.open(encoding="utf-8") as f:
        return [(r["symbol"], r["name"]) for r in csv.DictReader(f)]


def _stats(days: dict[date, list[MinuteBar]]) -> dict[date, tuple[int, int]]:
    """날짜 → (첫 5분 거래량, 그날 실제 변동폭 TR)."""
    out, prev_close = {}, None
    for d in sorted(days):
        bars = days[d]
        hi, lo = max(b.high for b in bars), min(b.low for b in bars)
        tr = hi - lo if prev_close is None else max(hi, prev_close) - min(lo, prev_close)
        out[d] = (sum(b.volume for b in bars if b.at.time() < RANGE_END), tr)
        prev_close = bars[-1].close
    return out


def _picks(d: date, data: dict[str, dict[date, list[MinuteBar]]], stats: dict[str, dict[date, tuple[int, int]]]
           ) -> list[tuple[str, float, bool, int, float]]:
    """(종목, 상대 거래량, 첫 5분 양봉, 5분 최고가, ATR) 상위 TOP_N. 오늘 09:04까지의 데이터만 쓴다."""
    out = []
    for sym, days in data.items():
        bars = days.get(d)
        if not bars:
            continue
        hist = [x for x in sorted(stats[sym]) if x < d][-LOOKBACK:]
        f5 = [b for b in bars if b.at.time() < RANGE_END]
        if len(hist) < LOOKBACK or len(f5) < 4:
            continue
        avg = sum(stats[sym][x][0] for x in hist) / LOOKBACK
        if avg <= 0:
            continue
        rv = stats[sym][d][0] / avg
        if rv >= 1:
            atr = sum(stats[sym][x][1] for x in hist) / LOOKBACK
            out.append((sym, rv, f5[-1].close > f5[0].open, max(b.high for b in f5), atr))
    return sorted(out, key=lambda x: -x[1])[:TOP_N]


def run_rotation(data_bars: dict[str, list[MinuteBar]], risk: RiskConfig, *, commission_rate: Decimal,
                 frictionless: bool = False, start: date | None = None, end: date | None = None
                 ) -> tuple[BacktestResult, dict[str, int]]:
    """frictionless=True면 수수료·호가 불리분 없이(이길 힘이 있는지 진단)."""
    rate = Decimal(0) if frictionless else commission_rate
    up = (lambda p: p) if frictionless else (lambda p: p + tick_size(p, is_etf=True))
    down = (lambda p: p) if frictionless else (lambda p: p - tick_size(p, is_etf=True))
    data = {s: by_day(b) for s, b in data_bars.items()}
    stats = {s: _stats(d) for s, d in data.items()}
    res = BacktestResult(initial=risk.initial_capital_krw)
    cash, traded = risk.initial_capital_krw, {}
    for d in sorted({x for days in data.values() for x in days}):
        if (start and d < start) or (end and d > end):
            continue
        slot = int(cash * INVEST / TOP_N)
        for sym, _rv, is_up, or_high, atr in _picks(d, data, stats):
            if not is_up:
                continue
            qty = buy = stop = 0
            sell = reason = None
            for b in data[sym][d]:
                t = b.at.time()
                if t < RANGE_END:
                    continue
                if not qty:
                    if t < LAST_ENTRY and b.high > or_high:
                        buy = up(round_to_tick(max(b.open, or_high), is_etf=True, direction="up"))
                        qty = slot // buy
                        while qty > 0 and qty * buy + estimate_commission(qty * buy, rate) > slot:
                            qty -= 1
                        if qty <= 0:
                            break  # 한 칸 돈으로 1주를 못 삼
                        stop = round_to_tick(int(buy - ATR_STOP * atr), is_etf=True, direction="down")
                    continue
                if b.low < stop:
                    sell, reason = down(min(b.open, stop)), "STOP_ATR"
                elif t >= FLAT_BY:
                    sell, reason = down(b.open), "FLAT_BY_CLOSE"
                if sell is not None:
                    break
            if qty and sell is None:
                sell, reason = down(data[sym][d][-1].close), "FLAT_LAST_BAR"
            if not qty or sell is None:
                continue
            fee = estimate_commission(qty * buy, rate) + estimate_commission(qty * sell, rate)
            pnl = qty * (sell - buy) - fee
            cash += pnl
            res.total_costs += fee
            res.round_trips.append(RoundTrip(d, d, qty, buy, sell, fee, pnl, f"{sym}:{reason}"))
            traded[sym] = traded.get(sym, 0) + 1
        res.equity_curve.append((d, cash))
    return res, traded


def _hold_equal(data_bars: dict[str, list[MinuteBar]], start: date, end: date) -> float:
    rets = []
    for bars in data_bars.values():
        days = by_day(bars)
        ds = [d for d in sorted(days) if start <= d <= end]
        if ds:
            rets.append(days[ds[-1]][-1].close / days[ds[0]][0].open - 1)
    return round(sum(rets) / len(rets) * 100, 2) if rets else 0.0


def _cell(r: BacktestResult) -> str:
    m = r.metrics()
    wr = f"{m['win_rate'] * 100:.0f}%" if m["win_rate"] is not None else "-"
    pf = m["profit_factor"] if m["profit_factor"] is not None else "-"
    return f"{m['return_pct']:+.1f}% / {m['max_drawdown_pct']:.1f}% / {m['round_trips']}회 / 승률 {wr} / PF {pf}"


def write_rotation_report(data_bars: dict[str, list[MinuteBar]], names: dict[str, str], risk: RiskConfig,
                          reports_dir: Path, *, commission_rate: Decimal) -> Path:
    usable = {s: b for s, b in data_bars.items() if any(x.volume for x in b)}
    no_vol = [s for s in data_bars if s not in usable]
    all_days = sorted({b.at.date() for bars in usable.values() for b in bars})
    if len(usable) < 3 or len(all_days) < 40:
        raise ValueError("거래량이 있는 ETF·기간이 부족하다(backfill.py --minutes kr-etf-universe로 받기)")
    dev, val = split_periods(all_days)
    kw = dict(commission_rate=commission_rate)
    lines = [
        "# 국내 ETF 여러 개 오가는 단타 (거래 몰린 ETF 5분 시가 범위 돌파)",
        "",
        f"- 생성: {datetime.now(KST).isoformat(timespec='seconds')}",
        f"- 후보 ETF {len(usable)}개(국내 주식형, 비과세): " + ", ".join(f"{names.get(s, s)}({s})" for s in usable),
    ]
    if no_vol:
        lines.append(f"- 거래량이 없어 제외: {', '.join(no_vol)}")
    lines += [
        f"- 개발 {dev[0]} ~ {dev[-1]} / 검증 {val[0]} ~ {val[-1]} · 수수료율 {commission_rate} + 사고팔 때 1틱씩 불리",
        f"- 규칙: 매일 상대 거래량 상위 {TOP_N}개 중 첫 5분 양봉만 5분 최고가 돌파 매수, ATR 10% 손절, 15:10 청산, 정수 주",
        "- **통과**: 개발·검증 두 구간 모두 수익 + 개발 구간 거래 20회 이상",
        "",
        "| 조건 | 개발 구간 (수익률 / 최대 낙폭 / 거래 / 승률 / PF) | 검증 구간 | 통과 |",
        "|---|---|---|---|",
    ]
    dv, traded = run_rotation(usable, risk, start=dev[0], end=dev[-1], **kw)
    vl, _ = run_rotation(usable, risk, start=val[0], end=val[-1], **kw)
    ok = dv.metrics()["return_pct"] > 0 and vl.metrics()["return_pct"] > 0 and len(dv.round_trips) >= 20
    lines.append(f"| 실제 비용 | {_cell(dv)} | {_cell(vl)} | {'✅' if ok else '✕'} |")
    zd, _ = run_rotation(usable, risk, frictionless=True, start=dev[0], end=dev[-1], **kw)
    zv, _ = run_rotation(usable, risk, frictionless=True, start=val[0], end=val[-1], **kw)
    lines.append(f"| 참고: 비용 0 (이길 힘이 있는지 진단) | {_cell(zd)} | {_cell(zv)} | |")
    lines.append(f"| 참고: 후보 똑같이 나눠 그냥 보유 | {_hold_equal(usable, dev[0], dev[-1]):+.1f}% "
                 f"| {_hold_equal(usable, val[0], val[-1]):+.1f}% | |")
    top = sorted(traded.items(), key=lambda kv: -kv[1])[:10]
    gross = [t.pnl + t.costs for t in dv.round_trips]
    avg_gross = (sum(g / (t.qty * t.entry_price) for g, t in zip(gross, dv.round_trips)) / len(gross) * 100
                 if gross else 0.0)
    lines += [
        "",
        f"- 개발 구간 거래당 평균 수익률(비용 전): {avg_gross:+.3f}% — 왕복 비용(수수료 약 0.03% + 2틱)보다 커야 남는다",
        f"- 개발 구간에 자주 산 ETF: {', '.join(f'{names.get(s, s)} {n}회' for s, n in top) or '-'}",
        "",
        "## 결론",
        "",
        "- **통과**: 단타형 후보 → 실제 트레이더에 넣기 전 페이퍼로 확인" if ok else "- **통과하지 못했다.**",
        "- 이 결과를 보고 숫자를 바꿔 다시 돌리면 과거에만 맞춘 규칙을 고르게 된다.",
        "",
    ]
    out = Path(reports_dir) / "backtest"
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"kr-etf-rotation-{datetime.now(KST):%Y%m%d-%H%M}.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path
