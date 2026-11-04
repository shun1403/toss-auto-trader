"""매수 근거 판정·결합과 근거 카드 (계획서 6.3·6.8·6.9·6.10, Task 9).

원칙
- 추세(L1)는 필수다. 실패하면 다른 근거와 무관하게 HOLD. 방식은 `entry.rule`로 고른다:
  trend = 현재가 > MA20 > MA60, breakout = 현재가 > 직전 N일 최고가(돌파 매매), hold = 조건 없이 통과(그냥 보유).
- 뉴스(V1)·이벤트(V2)·종목 상태(V3)는 거부권만 가진다. 청산을 일으키지도 않는다.
- shadow 근거는 계산·기록만 하고 판단에 쓰지 않는다.
- 데이터가 없거나 오래되면 그 근거는 "실패"다. 필수 근거가 실패하면 HOLD.
- 청산(보유 중)은 단순한 가격 규칙으로만 한다. trend: MA20 이탈, −3% 손절, 검증 후 Timestral.
  breakout: 직전 M일 최저가 이탈. hold: 전략으로는 팔지 않는다(손실 한도·긴급정지는 그대로).
- `entry.market_filter = false`면 L2(시장 흐름)는 참고로만 표시한다.

이 모듈은 주문 API에 접근하지 않는다. 판단 결과(`Dossier`)만 만든다.
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any

from toss_trader.config import StrategyConfig
from toss_trader.insights.events import EventCheck
from toss_trader.insights.reader import InsightRead
from toss_trader.ledger import Ledger
from toss_trader.market_data import Quote
from toss_trader.money import buy_quantity, round_to_tick, tick_size


class Decision(StrEnum):
    BUY = "BUY"
    SELL = "SELL"
    HOLD = "HOLD"


@dataclass(frozen=True)
class LayerResult:
    key: str
    label: str
    status: str  # active | shadow | veto
    passed: bool | None  # None = 데이터 없음/오래됨
    value: str = ""
    threshold: str = ""
    data_time: str | None = None
    detail: str = ""
    children: list[LayerResult] = field(default_factory=list)


@dataclass(frozen=True)
class EvidenceInputs:
    now: datetime
    symbol: str
    name: str
    quote: Quote
    best_ask: int | None
    best_bid: int | None
    market: InsightRead
    news: InsightRead
    forecast: InsightRead
    events: EventCheck
    warnings: list[str] | None
    trading_suspended: bool | None
    liquidation_trading: bool | None
    position_qty: int
    avg_cost: Decimal | None
    buy_budget: int | None
    commission_rate: Decimal | None
    recent_forecast_q90: list[float] = field(default_factory=list)  # 최근 거래일 순, 마지막이 오늘
    equity: int | None = None  # 평가자산(전략 현금 + 보유 평가). 비중 상한 계산용


@dataclass(frozen=True)
class Dossier:
    decided_at: datetime
    strategy_version: str
    symbol: str
    name: str
    decision: Decision
    qty: int | None
    limit_price: int | None
    layers: dict[str, LayerResult]
    reason_codes: list[str]
    data_time: datetime | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "decided_at": self.decided_at.isoformat(),
            "strategy_version": self.strategy_version,
            "symbol": self.symbol,
            "name": self.name,
            "decision": self.decision.value,
            "qty": self.qty,
            "limit_price": self.limit_price,
            "layers": {k: asdict(v) for k, v in self.layers.items()},
            "reason_codes": self.reason_codes,
            "data_time": self.data_time.isoformat() if self.data_time else None,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)


# ---------------------------------------------------------------- 값 꺼내기


def _dec(v: Any) -> Decimal | None:
    if v is None:
        return None
    try:
        return Decimal(str(v))
    except ArithmeticError:
        return None


def _won(v: Decimal | int | None) -> str:
    return "-" if v is None else f"{int(v):,}"


def _signed_pct(v: Decimal | float | None, digits: int = 1) -> str:
    if v is None:
        return "-"
    s = f"{float(v):+.{digits}f}%"
    return s.replace("-", "−")


def _big_krw(v: Any) -> str:
    d = _dec(v)
    if d is None:
        return "-"
    sign = "+" if d >= 0 else "−"
    a = abs(d)
    if a >= Decimal(10) ** 12:
        return f"{sign}{a / Decimal(10) ** 12:.1f}조"
    if a >= Decimal(10) ** 8:
        return f"{sign}{a / Decimal(10) ** 8:,.0f}억"
    return f"{sign}{a:,.0f}"


# ---------------------------------------------------------------- 계층별 판정


def _gap(price: int, target: Decimal) -> str:
    """매수선까지 남은 거리. 예: '+1,575원(+6.0%) 오르면'"""
    d = target - price
    return f"{_won(d)}원(+{d / price * 100:.1f}%) 더 오르면 통과"


def judge_breakout(inp: EvidenceInputs, market: dict[str, Any] | None, cfg: StrategyConfig) -> LayerResult:
    n = cfg.entry.breakout_high_days
    price = inp.quote.price if not inp.quote.stale else None
    high = _dec(market.get("etf_high_entry")) if market else None
    if price is None or high is None:
        return LayerResult("L1", "L1 돌파", "active", None, detail=f"현재가 또는 직전 {n}일 최고가 없음")
    passed = Decimal(price) > high
    text = f"현재가 {_won(price)} {'>' if passed else '≤'} 직전 {n}일 최고가 {_won(high)}"
    if not passed:
        text += f" · {_gap(price, high + 1)}"
    return LayerResult("L1", "L1 돌파", "active", passed, value=text,
                       data_time=inp.quote.at.isoformat() if inp.quote.at else None)


def judge_trend(inp: EvidenceInputs, market: dict[str, Any] | None, cfg: StrategyConfig | None = None) -> LayerResult:
    if cfg is not None and cfg.entry.rule == "breakout":
        return judge_breakout(inp, market, cfg)
    if cfg is not None and cfg.entry.rule == "hold":
        ok = not inp.quote.stale and inp.quote.price is not None
        return LayerResult("L1", "L1 보유", "active", True if ok else None,
                           value="그냥 보유 전략: 가격 조건 없이 사서 계속 보유" if ok else "",
                           detail="" if ok else "현재가 없음")
    price = inp.quote.price if not inp.quote.stale else None
    ma20 = _dec(market.get("etf_ma20")) if market else None
    ma60 = _dec(market.get("etf_ma60")) if market else None
    if price is None or ma20 is None or ma60 is None:
        return LayerResult("L1", "L1 추세", "active", None, detail="현재가 또는 이동평균 없음")
    passed = Decimal(price) > ma20 and ma20 > ma60
    text = (f"현재가 {_won(price)} {'>' if price > ma20 else '≤'} MA20 {_won(ma20)} · "
            f"MA20 {_won(ma20)} {'>' if ma20 > ma60 else '≤'} MA60 {_won(ma60)}")
    if price <= ma20:
        text += f" · 현재가가 MA20보다 {_gap(price, ma20 + 1).replace(' 통과', '')}"
    return LayerResult(
        "L1", "L1 추세", "active", passed,
        value=text,
        data_time=inp.quote.at.isoformat() if inp.quote.at else None,
    )


_L2_ITEMS = [
    ("kospi_regime", "① KOSPI 국면"),
    ("flow", "② 수급"),
    ("overseas", "③ 해외"),
    ("fx", "④ 환율"),
    ("volatility", "⑤ 변동성"),
]


def _l2_text(key: str, it: dict[str, Any]) -> str:
    v, t = it.get("value"), it.get("threshold")
    if key == "kospi_regime":
        return f"{_won(_dec(v))} {'>' if it.get('passed') else '≤'} MA60 {_won(_dec(t))}"
    if key == "flow":
        return f"외국인+기관 5일 {_big_krw(v)} (1년 하위10% 기준 {_big_krw(t)})"
    if key == "overseas":
        return f"{it.get('detail') or 'SPY'} 전일 {_signed_pct(_dec(v))}"
    if key == "fx":
        return f"USD/KRW 5일 {_signed_pct(_dec(v))}"
    if key == "volatility":
        vv, tt = _dec(v), _dec(t)
        return f"{float(vv) * 100:.1f}% (상위10% 기준 {float(tt) * 100:.1f}%)" if vv is not None and tt is not None else "-"
    return str(v)


def judge_market(market: dict[str, Any] | None, cfg: StrategyConfig) -> LayerResult:
    m = cfg.market
    statuses = {
        "kospi_regime": m.kospi_regime.status, "flow": m.flow.status, "overseas": m.overseas.status,
        "fx": m.fx.status, "volatility": m.volatility.status,
    }
    if market is None:
        return LayerResult("L2", "L2 시장 흐름", "active", None, detail="시장 지표 없음/오래됨")
    children = []
    for key, label in _L2_ITEMS:
        it = market.get("items", {}).get(key) or {}
        passed = it.get("passed")
        text = _l2_text(key, it) if it else "데이터 없음"
        children.append(LayerResult(key, label, statuses[key], passed, value=text, data_time=it.get("data_time"),
                                    detail=it.get("detail", "") if key == "fx" else ""))
    active = [c for c in children if c.status == "active"]
    if any(c.passed is None for c in active):
        return LayerResult("L2", "L2 시장 흐름", "active", None, value=f"?/{len(active)}",
                           detail="active 항목 데이터 없음", children=children)
    n_pass = sum(1 for c in active if c.passed)
    if len(active) >= m.min_active_for_ratio:
        passed = Decimal(n_pass) / Decimal(len(active)) >= m.min_pass_ratio
    else:
        passed = n_pass == len(active)
    return LayerResult("L2", "L2 시장 흐름", "active", passed, value=f"{n_pass}/{len(active)}", children=children)


def _forecast_point(data: dict[str, Any], level: float) -> float | None:
    levels, qs = data.get("quantile_levels") or [], data.get("quantiles") or []
    for lv, q in zip(levels, qs):
        if abs(lv - level) < 1e-9:
            return math.expm1(float(q))  # 로그수익률 → 단순수익률
    return None


def judge_forecast(inp: EvidenceInputs, cfg: StrategyConfig) -> LayerResult:
    rule = cfg.forecast
    data = inp.forecast.data if inp.forecast.ok else None
    if not data or data.get("status") != "OK":
        return LayerResult("L3", "L3 Timestral", rule.status, None, detail="예측 없음/실패/오래됨")
    med, q10, q90 = (_forecast_point(data, x) for x in (0.5, 0.1, 0.9))
    if med is None or q10 is None or q90 is None:
        return LayerResult("L3", "L3 Timestral", rule.status, None, detail="분위수 형식 오류")
    price = inp.quote.price or 0
    rate = float(inp.commission_rate or 0)
    slippage = tick_size(price, is_etf=True) / price * 100 if price else 0.0
    cost_pct = 2 * rate * 100 + slippage
    edge = cost_pct + float(rule.min_median_edge_pct)
    passed = med * 100 > edge and q10 * 100 > float(rule.min_q10_return_pct)
    return LayerResult(
        "L3", "L3 Timestral", rule.status, passed,
        value=f"{data.get('model_size', '?')} · {rule.horizon_days}일 중앙값 {_signed_pct(med * 100)} / "
              f"q10 {_signed_pct(q10 * 100)} / q90 {_signed_pct(q90 * 100)}",
        threshold=f"중앙값 > {edge:.2f}% · q10 > {rule.min_q10_return_pct}%",
        data_time=data.get("generated_at"),
    )


def judge_news(inp: EvidenceInputs) -> LayerResult:
    data = inp.news.data if inp.news.ok else None
    if not data or data.get("status") != "OK" or data.get("market_risk") not in ("LOW", "MEDIUM", "HIGH"):
        return LayerResult("V1", "V1 뉴스", "veto", None, detail=f"뉴스 분석 없음 ({inp.news.status.value})")
    risk = data["market_risk"]
    ids = sorted({e for d in data.get("drivers", []) for e in d.get("evidence_ids", [])})
    return LayerResult("V1", "V1 뉴스", "veto", risk != "HIGH",
                       value=f'{risk} — "{data.get("summary", "")}"' + (f" [{', '.join(ids)}]" if ids else ""),
                       data_time=data.get("generated_at"))


EVENT_LABELS = {
    "FOMC_RESULT": "FOMC 결과",
    "BOK_RATE": "금통위",
    "US_CPI": "미국 CPI",
    "US_JOBS": "미국 고용",
    "OPTION_EXPIRY": "옵션 만기",
    "QUAD_WITCHING": "동시 만기",
}


def judge_events(inp: EvidenceInputs) -> LayerResult:
    ev = inp.events
    nxt = ""
    if ev.next_event:
        nxt = f" (다음: {ev.next_event[0].strftime('%m-%d')} {EVENT_LABELS.get(ev.next_event[1], ev.next_event[1])})"
    if ev.blocked is None:
        return LayerResult("V2", "V2 이벤트", "veto", None, detail="; ".join(ev.reasons) or "일정 정보 없음")
    if ev.blocked:
        return LayerResult("V2", "V2 이벤트", "veto", False, value="; ".join(ev.reasons) + nxt)
    return LayerResult("V2", "V2 이벤트", "veto", True, value="해당 없음" + nxt)


def judge_stock(inp: EvidenceInputs) -> LayerResult:
    if inp.warnings is None or inp.trading_suspended is None or inp.liquidation_trading is None:
        return LayerResult("V3", "V3 종목 상태", "veto", None, detail="종목 상태 조회 실패")
    problems = list(inp.warnings)
    if inp.trading_suspended:
        problems.append("거래정지")
    if inp.liquidation_trading:
        problems.append("정리매매")
    return LayerResult("V3", "V3 종목 상태", "veto", not problems, value=", ".join(problems) or "유의사항 없음")


# ---------------------------------------------------------------- 결합 (6.8) · 청산 (6.10)


def decide(inp: EvidenceInputs, cfg: StrategyConfig) -> Dossier:
    market = inp.market.data if inp.market.ok else None
    layers = {
        "L1": judge_trend(inp, market, cfg),
        "L2": judge_market(market, cfg),
        "L3": judge_forecast(inp, cfg),
        "V1": judge_news(inp),
        "V2": judge_events(inp),
        "V3": judge_stock(inp),
    }
    if not cfg.entry.market_filter:  # 시장 흐름은 참고로만
        layers["L2"] = replace(layers["L2"], status="shadow")
    if not cfg.veto.news_veto:  # 뉴스 위험은 참고로만
        layers["V1"] = replace(layers["V1"], status="shadow")
    reasons: list[str] = []
    qty = limit = None

    if inp.position_qty > 0:
        decision, qty, limit = _decide_exit(inp, cfg, market, reasons)
    else:
        decision = Decision.BUY
        if inp.quote.stale or inp.quote.price is None:
            reasons.append("PRICE_STALE")
        for key in ("L1", "L2"):
            r = layers[key]
            if r.status == "shadow":
                continue
            if r.passed is None:
                reasons.append(f"{key}_NO_DATA")
            elif not r.passed:
                reasons.append(f"{key}_FAIL")
        l3 = layers["L3"]
        if l3.status == "active":
            if l3.passed is None:
                reasons.append("L3_NO_DATA")
            elif not l3.passed:
                reasons.append("L3_FAIL")
        veto_codes = {"V1": "V1_NEWS_HIGH", "V2": "V2_EVENT_DAY", "V3": "V3_STOCK_STATE"}
        for key, code in veto_codes.items():
            r = layers[key]
            if r.status == "shadow":
                continue
            if r.passed is None:
                reasons.append(f"{key}_NO_DATA")
            elif not r.passed:
                reasons.append(code)
        if inp.best_ask is None:
            reasons.append("ORDERBOOK_MISSING")
        elif inp.buy_budget is None or inp.commission_rate is None:
            reasons.append("BUDGET_UNKNOWN")
        else:
            limit = round_to_tick(inp.best_ask, is_etf=True, direction="up")
            qty = buy_quantity(inp.buy_budget, limit, inp.commission_rate)
            pct = cfg.sizing.max_position_pct
            if pct < 100 and inp.equity is not None:  # 비중 상한
                cap = int(Decimal(inp.equity) * pct / 100)
                qty = min(qty, buy_quantity(cap, limit, inp.commission_rate))
            if qty == 0:
                reasons.append("QTY_ZERO")
        if reasons:
            decision, qty, limit = Decision.HOLD, None, None

    return Dossier(
        decided_at=inp.now,
        strategy_version=cfg.version,
        symbol=inp.symbol,
        name=inp.name,
        decision=decision,
        qty=qty,
        limit_price=limit,
        layers=layers,
        reason_codes=reasons,
        data_time=inp.quote.at,
    )


def _decide_exit(
    inp: EvidenceInputs, cfg: StrategyConfig, market: dict[str, Any] | None, reasons: list[str]
) -> tuple[Decision, int | None, int | None]:
    price = inp.quote.price if not inp.quote.stale else None
    rules = cfg.exit
    if cfg.entry.rule == "breakout":
        low = _dec(market.get("etf_low_exit")) if market else None
        if price is not None and low is not None and Decimal(price) < low:
            reasons.append("EXIT_BREAKDOWN")
    elif cfg.entry.rule == "trend" and price is not None and inp.avg_cost is not None:
        if Decimal(price) <= inp.avg_cost * (1 - rules.stop_loss_pct / 100):
            reasons.append("STOP_LOSS")
    ma20 = _dec(market.get("etf_ma20")) if market else None
    if (cfg.entry.rule == "trend" and rules.exit_below_ma_short and price is not None and ma20 is not None
            and Decimal(price) < ma20):
        reasons.append("EXIT_TREND")
    n = rules.forecast_exit_consecutive_days
    if (
        cfg.entry.rule != "hold"
        and rules.forecast_exit_status == "active"
        and len(inp.recent_forecast_q90) >= n
        and all(q < 0 for q in inp.recent_forecast_q90[-n:])
    ):
        reasons.append("EXIT_FORECAST")
    if not reasons:
        reasons.append("ALREADY_HELD")
        return Decision.HOLD, None, None
    if inp.best_bid is None:
        reasons.append("ORDERBOOK_MISSING")
        return Decision.HOLD, None, None
    return Decision.SELL, inp.position_qty, round_to_tick(inp.best_bid, is_etf=True, direction="down")


# ---------------------------------------------------------------- 근거 카드 (6.9)

_MARK = {True: "✅", False: "❌", None: "⚠️"}


def _mark(r: LayerResult) -> str:
    return "·" if r.status == "shadow" else _MARK[r.passed]


def _line(label: str, mark: str, text: str) -> str:
    pad = 14 - sum(2 if ord(ch) > 0x2E7F else 1 for ch in label)
    return f"{label}{' ' * max(pad, 1)}{mark}  {text}".rstrip()


def render_markdown(d: Dossier, risk_line: str | None = None) -> str:
    head = f"[근거 카드] {d.decided_at.strftime('%Y-%m-%d %H:%M')}  {d.name}({d.symbol})  → 판단: {d.decision.value}"
    if d.decision is not Decision.HOLD:
        head += f" {d.qty}주 @ {_won(d.limit_price)}"
    data_time = d.data_time.strftime("%H:%M:%S") if d.data_time else "-"
    lines = [head, f"전략 v{d.strategy_version} · 데이터 기준 {data_time}", ""]
    for key in ("L1", "L2", "L3", "V1", "V2", "V3"):
        r = d.layers.get(key)
        if r is None:
            continue
        if key == "L2":
            lines.append(_line(r.label, _mark(r), f"{r.value} (active)".strip() if r.value else r.detail))
            for c in r.children:
                text = f"shadow ({c.value})" if c.status == "shadow" else c.value
                lines.append(_line(f"  {c.label}", _mark(c), text))
            continue
        text = r.value or r.detail
        if r.status == "shadow":
            text = f"shadow · {text}"
        lines.append(_line(r.label, _mark(r), text))
    if risk_line:
        lines.append(_line("위험 게이트", "✅", risk_line))
    if d.reason_codes:
        lines.append("")
        lines.append("사유: " + ", ".join(d.reason_codes))
    return "\n".join(lines) + "\n"


def save_dossier(ledger: Ledger, d: Dossier, reports_dir: Path, risk_line: str | None = None) -> int:
    cur = ledger.conn.execute(
        "INSERT INTO evidence_dossiers(decided_at, strategy_version, symbol, decision, layers_json, reason_codes) "
        "VALUES (?,?,?,?,?,?)",
        (d.decided_at.isoformat(), d.strategy_version, d.symbol, d.decision.value,
         json.dumps(d.to_dict()["layers"], ensure_ascii=False), json.dumps(d.reason_codes)),
    )
    path = Path(reports_dir) / "evidence" / f"{d.decided_at.strftime('%Y%m%d')}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    block = "```text\n" + render_markdown(d, risk_line) + "```\n"
    with path.open("a", encoding="utf-8") as f:
        if path.stat().st_size:
            f.write("\n")
        f.write(block)
    return int(cur.lastrowid)
