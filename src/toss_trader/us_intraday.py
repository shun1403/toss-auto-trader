"""미장 단타 백테스트(`scripts/backtest.py --us-intraday`). 실제 트레이더는 바꾸지 않는다.

토스 API 조건(명세 1.2.28)을 그대로 반영한다
- 10만원(약 70달러)으로는 대부분 1주를 못 사므로 소수점 수량 → **금액 주문·시장가만** 가능
- 금액·소수점 주문은 **정규장 시작 ~ 마감 1시간 전**만 접수 → 15:00(뉴욕) 전에 청산(15:00 봉에서 시장가)
- 공매도 없음(매수만), 레버리지 ETF 없음
비용: 매매 수수료(한 번에 `commission`, 기본 0.1% — 계좌 실제 값은 GET /commissions로 확인)
     + 시장가 체결 불리분(`slippage_bps`, 기본 3bp)을 사고팔 때마다. 환전 비용·양도세는 제외(아래 보고서에 적음)
자금: 평가자산의 80%(10만원 중 예비금 2만원 제외와 같은 비율)를 매번 소수점 수량으로 투자, 수익은 복리

규칙(숫자 고정, 매수만, 하루 최대 2번, 14:30 이후 신규 없음)
- 5분 시가 범위(Concretum 'Can Day Trading Really Be Profitable'의 매수 쪽): 첫 5분 봉 묶음이 양봉이면 09:35에 매수,
  범위 최저가 이탈 손절, 15:00 청산
- 30분 시가 범위 돌파: 30분 최고가를 1분봉 종가가 넘으면 매수 → +1% 목표·범위 최저가 이탈·15:00
- 변동성 돌파: 당일 시가 + 0.5 × 전날 정규장 변동폭을 넘으면 매수 → 15:00
- 시가 매수 → 15:00 매도(기준선)
"""

from __future__ import annotations

import csv
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from toss_trader.backtest import max_drawdown_pct, split_periods

ET = ZoneInfo("America/New_York")
KST = ZoneInfo("Asia/Seoul")
OPEN, CLOSE = time(9, 30), time(16, 0)
FLAT_BY = time(15, 0)  # 금액·소수점 주문 접수 마감(마감 1시간 전)
LAST_ENTRY = time(14, 30)
MAX_TRADES = 2
INVEST = 0.8


@dataclass(frozen=True)
class UsBar:
    at: datetime  # 뉴욕 시간, 봉 시작
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0  # 예전 파일(거래량 열 없음)은 0


def save_us_minutes(path: Path, rows: list[tuple]) -> None:
    """rows: (시각, 시가, 고가, 저가, 종가[, 거래량])."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["datetime", "open", "high", "low", "close", "volume"])
        for at, o, h, lo, c, *v in rows:
            w.writerow([at.isoformat(), o, h, lo, c, v[0] if v else ""])


def load_us_minutes(path: Path) -> list[UsBar]:
    with path.open(encoding="utf-8") as f:
        return [UsBar(datetime.fromisoformat(r["datetime"]).astimezone(ET), float(r["open"]), float(r["high"]),
                      float(r["low"]), float(r["close"]), float(r.get("volume") or 0))
                for r in csv.DictReader(f)]


def us_days(bars: list[UsBar]) -> dict[date, list[UsBar]]:
    """정규장(09:30~16:00, 뉴욕) 봉만 날짜별로."""
    out: dict[date, list[UsBar]] = {}
    for b in sorted(bars, key=lambda b: b.at):
        b = UsBar(b.at.astimezone(ET), b.open, b.high, b.low, b.close, b.volume)
        if OPEN <= b.at.time() < CLOSE:
            out.setdefault(b.at.date(), []).append(b)
    return out


@dataclass
class UsResult:
    equity: list[tuple[date, float]] = field(default_factory=list)
    trades: list[float] = field(default_factory=list)  # 거래별 순수익률(비용 포함)
    costs: float = 0.0  # 비용 합계(초기 자산 대비 비율 누적)

    def metrics(self) -> dict[str, Any]:
        eq = [e for _, e in self.equity] or [1.0]
        wins = [r for r in self.trades if r > 0]
        losses = [r for r in self.trades if r <= 0]
        return {
            "return_pct": round((eq[-1] - 1) * 100, 2),
            "max_drawdown_pct": round(max_drawdown_pct([1.0] + eq), 2),
            "trades": len(self.trades),
            "win_rate": round(len(wins) / len(self.trades), 3) if self.trades else None,
            "profit_factor": round(sum(wins) / abs(sum(losses)), 2) if losses and sum(losses) else None,
        }


@dataclass
class _Day:
    bars: list[UsBar]
    prev: tuple[float, float, float, float] | None  # 전날 (시가, 고가, 저가, 종가)
    data: dict[str, Any]


@dataclass(frozen=True)
class UsRule:
    key: str
    label: str
    prepare: Callable[[_Day], bool]
    entry: Callable[[int, UsBar, _Day], float | None]
    exit: Callable[[int, UsBar, _Day, float], tuple[float, str] | None]


def _mins(t: time) -> int:
    return t.hour * 60 + t.minute


def _range_rule(minutes: int, take_profit: float | None, first_candle: bool):
    start = _mins(OPEN) + minutes

    def prepare(s: _Day) -> bool:
        rng = [b for b in s.bars if _mins(b.at.time()) < start]
        if len(rng) < minutes * 0.8:
            return False
        s.data.update(hi=max(b.high for b in rng), lo=min(b.low for b in rng), done=False,
                      up=rng[-1].close > rng[0].open)
        return True

    def entry(i: int, b: UsBar, s: _Day) -> float | None:
        if _mins(b.at.time()) < start:
            return None
        if first_candle:  # 첫 5분이 양봉이면 범위가 끝난 첫 봉 시가에 한 번 매수
            if s.data["done"] or not s.data["up"]:
                return None
            s.data["done"] = True
            return b.open
        return b.close if b.close > s.data["hi"] else None

    def exit_(i: int, b: UsBar, s: _Day, px: float) -> tuple[float, str] | None:
        if b.low < s.data["lo"]:
            return min(b.open, s.data["lo"]), "STOP_RANGE_LOW"
        if take_profit is not None and b.high >= px * (1 + take_profit / 100):
            return px * (1 + take_profit / 100), "TAKE_PROFIT"
        return None

    return prepare, entry, exit_


def _vb(k: float):
    def prepare(s: _Day) -> bool:
        if s.prev is None or not s.bars:
            return False
        s.data.update(target=s.bars[0].open + k * (s.prev[1] - s.prev[2]), done=False)
        return True

    def entry(i: int, b: UsBar, s: _Day) -> float | None:
        if s.data["done"] or b.high < s.data["target"]:
            return None
        s.data["done"] = True
        return max(b.open, s.data["target"])

    return prepare, entry, lambda i, b, s, px: None


def _open_close():
    def prepare(s: _Day) -> bool:
        s.data["done"] = False
        return True

    def entry(i: int, b: UsBar, s: _Day) -> float | None:
        if s.data["done"]:
            return None
        s.data["done"] = True
        return b.open

    return prepare, entry, lambda i, b, s, px: None


US_RULES: list[UsRule] = [
    UsRule("orb5_first", "5분 시가 범위 (첫 5분 양봉이면 매수)", *_range_rule(5, None, first_candle=True)),
    UsRule("orb30", "30분 시가 범위 돌파 (+1% 목표)", *_range_rule(30, 1.0, first_candle=False)),
    UsRule("vb", "변동성 돌파 k=0.5", *_vb(0.5)),
    UsRule("open_close", "시가 매수 → 15:00 매도 (기준선)", *_open_close()),
]


def run_us(days: dict[date, list[UsBar]], rule: UsRule, *, commission: float, slippage_bps: float,
           start: date | None = None, end: date | None = None) -> UsResult:
    res = UsResult()
    equity = 1.0
    slip = slippage_bps / 10_000
    order = sorted(days)
    for k, d in enumerate(order):
        if (start and d < start) or (end and d > end):
            continue
        bars = days[d]
        pb = days[order[k - 1]] if k > 0 else None
        prev = (pb[0].open, max(b.high for b in pb), min(b.low for b in pb), pb[-1].close) if pb else None
        s = _Day(bars, prev, {})
        held: float | None = None  # 매수 체결가(불리분 포함)
        trades = 0
        if bars and rule.prepare(s):
            for i, b in enumerate(bars):
                t = b.at.time()
                if held is not None:
                    hit = rule.exit(i, b, s, held)
                    if hit is None and t >= FLAT_BY:
                        hit = (b.open, "FLAT_BY")  # 15:00 봉 시가에 시장가 청산
                    if hit:
                        sell = hit[0] * (1 - slip)
                        r = (sell * (1 - commission)) / (held * (1 + commission)) - 1
                        equity *= 1 + INVEST * r
                        res.trades.append(r)
                        res.costs += INVEST * (2 * commission + 2 * slip)
                        held = None
                        continue
                if held is None and trades < MAX_TRADES and t < LAST_ENTRY:
                    want = rule.entry(i, b, s)
                    if want is not None:
                        held, trades = want * (1 + slip), trades + 1
            if held is not None:  # 15:00 봉이 없던 날(조기 폐장)
                sell = bars[-1].close * (1 - slip)
                r = (sell * (1 - commission)) / (held * (1 + commission)) - 1
                equity *= 1 + INVEST * r
                res.trades.append(r)
        res.equity.append((d, equity))
    return res


def hold_us(days: dict[date, list[UsBar]], start: date, end: date) -> float:
    ds = [d for d in sorted(days) if start <= d <= end and days[d]]
    return round((days[ds[-1]][-1].close / days[ds[0]][0].open - 1) * 100, 2) if ds else 0.0


def _cell(r: UsResult) -> str:
    m = r.metrics()
    wr = f"{m['win_rate'] * 100:.0f}%" if m["win_rate"] is not None else "-"
    return f"{m['return_pct']:+.1f}% / {m['max_drawdown_pct']:.1f}% / {m['trades']}회 / 승률 {wr}"


def write_us_intraday_report(
    data: dict[str, list[UsBar]], reports_dir: Path, *, commission: float, slippage_bps: float,
) -> Path:
    lines = [
        "# 미장 단타 백테스트",
        "",
        f"- 생성: {datetime.now(KST).isoformat(timespec='seconds')}",
        f"- 비용: 수수료 한 번에 {commission * 100:.3f}% + 시장가 불리분 {slippage_bps:g}bp (사고팔 때마다). "
        "환전 비용·양도세(연 250만원 초과분 22%)는 제외",
        "- 토스 조건 반영: 소수점(금액) 주문은 시장가만, 정규장 시작 ~ 마감 1시간 전(뉴욕 15:00)만 → 15:00 청산. 매수만, 하루 최대 2번",
        f"- 자금: 평가자산의 {INVEST:.0%}를 매번 투자, 복리. 숫자는 미리 고정(튜닝 없음)",
        "- **통과**: 개발·검증 두 구간 모두 수익 + 개발 구간 거래 20회 이상",
        "",
    ]
    passed = []
    for sym, bars in data.items():
        days = us_days(bars)
        ds = sorted(days)
        if len(ds) < 20:
            lines += [f"## {sym}", "", f"- 데이터가 {len(ds)}거래일뿐이라 건너뜀", ""]
            continue
        dev, val = split_periods(ds)
        lines += [f"## {sym} — {len(ds)}거래일 (개발 {dev[0]} ~ {dev[-1]} / 검증 {val[0]} ~ {val[-1]})", "",
                  "| 방식 | 개발 구간 (수익률 / 최대 낙폭 / 거래 / 승률) | 검증 구간 | 통과 |", "|---|---|---|---|"]
        for rule in US_RULES:
            kw = dict(commission=commission, slippage_bps=slippage_bps)
            dv = run_us(days, rule, start=dev[0], end=dev[-1], **kw)
            vl = run_us(days, rule, start=val[0], end=val[-1], **kw)
            ok = dv.metrics()["return_pct"] > 0 and vl.metrics()["return_pct"] > 0 and len(dv.trades) >= 20
            passed += [f"{sym} {rule.label}"] if ok else []
            lines.append(f"| {rule.label} | {_cell(dv)} | {_cell(vl)} | {'✅' if ok else '✕'} |")
        lines += [f"| 참고: 그냥 보유 | {hold_us(days, dev[0], dev[-1]):+.1f}% | {hold_us(days, val[0], val[-1]):+.1f}% | |", ""]
    lines += ["## 결론", ""]
    lines.append(f"- 통과: **{', '.join(passed)}**" if passed else "- **통과한 규칙이 없다.**")
    lines += [
        "- 통과해도 그냥 보유보다 낮으면 단타를 할 이유가 약하다. 실제 트레이더로 옮기려면 달러 장부·소수점 수량·시장가·"
        "새벽 일정(한국 23:30~05:00)까지 바꿔야 하므로, 통과한 것만 페이퍼로 먼저 확인한다.",
        "- 이 결과를 보고 숫자를 바꿔 다시 돌리면 과거에만 맞춘 규칙을 고르게 된다.",
        "",
    ]
    out = Path(reports_dir) / "backtest"
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"us-intraday-{datetime.now(KST):%Y%m%d-%H%M}.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path
