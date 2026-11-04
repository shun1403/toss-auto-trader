"""국장 장중 모멘텀 백테스트(`scripts/backtest.py --kr-momentum`). 실제 트레이더는 바꾸지 않는다.

근거: Gao·Han·Li·Zhou(2018, Journal of Financial Economics) "Market intraday momentum" — 장 시작 30분 수익률
(전날 종가 대비)이 마지막 30분 수익률을 예측한다. 미국 ETF에서 처음 보고됐고 이후 여러 나라에서 확인됐다.
예측력이 작아 비용을 빼면 남기 어렵다는 평가가 있지만, 국내 ETF는 수수료 0.015%·지정가 주문이라 시험해 본다.

한국 장 시간에 맞춘 규칙(숫자 고정, 매수만)
- 신호: 09:29 봉 종가 ÷ 전날 마지막 연속매매 봉(15:19) 종가 − 1 > 0
- 신호가 있는 날: 14:50 봉 시가(+1틱)에 매수 → 15:19 봉 종가(−1틱)에 매도. 동시호가(15:20~)는 쓰지 않는다
- 기준선: 신호와 관계없이 매일 같은 시간에 사고팖(신호가 쓸모 있는지 보는 비교)
- 신호 진단(비용 전): 신호 있는 날·없는 날의 마지막 30분 평균 수익률
"""

from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from toss_trader.backtest import BacktestResult, split_periods
from toss_trader.config import RiskConfig
from toss_trader.intraday import MinuteBar, by_day
from toss_trader.short_term import _Book, _cell, _down, _passes, _up

KST = ZoneInfo("Asia/Seoul")
SIGNAL_AT = time(9, 30)  # 이 시각 전 마지막 봉 = 첫 30분 끝
ENTRY_AT = time(14, 50)  # 마지막 30분 시작(연속매매는 15:20까지)


def _last_half(bars: list[MinuteBar]) -> tuple[MinuteBar, MinuteBar] | None:
    tail = [b for b in bars if b.at.time() >= ENTRY_AT]
    return (tail[0], tail[-1]) if len(tail) >= 20 else None  # 마지막 30분 봉이 대부분 있어야 함


def signals(days: dict[date, list[MinuteBar]]) -> dict[date, tuple[float, float]]:
    """날짜 → (첫 30분 수익률, 마지막 30분 수익률). 계산에 필요한 봉이 모자란 날은 빠진다."""
    out: dict[date, tuple[float, float]] = {}
    order = sorted(days)
    for k in range(1, len(order)):
        prev, bars = days[order[k - 1]], days[order[k]]
        head = [b for b in bars if b.at.time() < SIGNAL_AT]
        last = _last_half(bars)
        if not prev or len(head) < 20 or last is None:
            continue
        r1 = head[-1].close / prev[-1].close - 1
        out[order[k]] = (r1, last[1].close / last[0].open - 1)
    return out


def run_momentum(days: dict[date, list[MinuteBar]], risk: RiskConfig, *, commission_rate: Decimal, always: bool = False,
                 start: date | None = None, end: date | None = None) -> BacktestResult:
    book = _Book(risk, commission_rate)
    sig = signals(days)
    for d in sorted(days):
        if (start and d < start) or (end and d > end):
            continue
        s = sig.get(d)
        if s is not None and (always or s[0] > 0):
            entry, exit_ = _last_half(days[d])  # type: ignore[misc]
            if book.buy(d, _up(entry.open)):
                book.sell(d, _down(exit_.close), "LAST_HALF_HOUR")
                book.res.days_in_market += 1
        book.res.equity_curve.append((d, book.cash))
    return book.res


def _diag(sig: dict[date, tuple[float, float]], a: date, b: date) -> str:
    on = [r2 for d, (r1, r2) in sig.items() if a <= d <= b and r1 > 0]
    off = [r2 for d, (r1, r2) in sig.items() if a <= d <= b and r1 <= 0]

    def avg(xs: list[float]) -> str:
        return f"{sum(xs) / len(xs) * 100:+.3f}% ({len(xs)}일)" if xs else "-"

    return f"신호 있는 날 {avg(on)} · 없는 날 {avg(off)}"


def write_kr_momentum_report(data: dict[str, list[MinuteBar]], risk: RiskConfig, reports_dir: Path, *,
                             commission_rate: Decimal) -> Path:
    kw = dict(commission_rate=commission_rate)
    lines = [
        "# 국장 장중 모멘텀 백테스트 (첫 30분 → 마지막 30분)",
        "",
        f"- 생성: {datetime.now(KST).isoformat(timespec='seconds')}",
        f"- 근거: Gao·Han·Li·Zhou(2018, JFE) 'Market intraday momentum'. 숫자 고정, 매수만, 수수료율 {commission_rate}",
        "- 규칙: 09:30 가격이 전날 종가보다 높으면 14:50 시가(+1틱) 매수 → 15:19 종가(−1틱) 매도. 동시호가는 쓰지 않음",
        "- **통과**: 개발·검증 두 구간 모두 수익 + 개발 구간 거래 20회 이상. 기준선(매일 매매)보다 나아야 신호가 쓸모 있다",
        "",
    ]
    passed = []
    for sym, bars in data.items():
        days = by_day(bars)
        ds = sorted(days)
        if len(ds) < 30:
            lines += [f"## {sym}", "", f"- 데이터가 {len(ds)}거래일뿐이라 건너뜀", ""]
            continue
        dev, val = split_periods(ds)
        sig = signals(days)
        mom = [run_momentum(days, risk, start=a, end=b, **kw) for a, b in ((dev[0], dev[-1]), (val[0], val[-1]))]
        base = [run_momentum(days, risk, always=True, start=a, end=b, **kw) for a, b in ((dev[0], dev[-1]), (val[0], val[-1]))]
        ok = _passes(*mom) and all(m.final_equity > bl.final_equity for m, bl in zip(mom, base))
        passed += [sym] if ok else []
        lines += [
            f"## {sym} — {len(ds)}거래일 (개발 {dev[0]} ~ {dev[-1]} / 검증 {val[0]} ~ {val[-1]})",
            "",
            "| 방식 | 개발 구간 (수익률 / 최대 낙폭 / 거래 / 승률) | 검증 구간 | 통과 |",
            "|---|---|---|---|",
            f"| 장중 모멘텀 (09:30 상승일만) | {_cell(mom[0])} | {_cell(mom[1])} | {'✅' if ok else '✕'} |",
            f"| 기준선 (매일 14:50 → 15:19) | {_cell(base[0])} | {_cell(base[1])} | |",
            "",
            f"- 신호 진단(비용 전, 마지막 30분 평균): 개발 {_diag(sig, dev[0], dev[-1])} / 검증 {_diag(sig, val[0], val[-1])}",
            "",
        ]
    lines += ["## 결론", ""]
    lines.append(f"- 통과: **{', '.join(passed)}** → 페이퍼 운영으로 한 번 더 확인할 후보" if passed
                 else "- **통과한 종목이 없다.**")
    lines += [
        "- 신호 진단에서 '있는 날'과 '없는 날' 평균 차이가 거래비용(왕복 약 0.03% + 호가 2틱)보다 작으면 실전에서 남기 어렵다.",
        "- 이 결과를 보고 시각·기준을 바꿔 다시 돌리면 과거에만 맞춘 규칙을 고르게 된다.",
        "",
    ]
    out = Path(reports_dir) / "backtest"
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"kr-momentum-{datetime.now(KST):%Y%m%d-%H%M}.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path
