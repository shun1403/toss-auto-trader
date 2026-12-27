"""하프 켈리 목표 비중과 리밸런싱 판단. 종목 하나에 묶이지 않는 순수 함수만 둔다(주문·원장·API 접근 없음).

쓰는 순서 (실운영과 백테스트가 같은 함수를 부른다)
1. `return_stats(종가들)`  — 판단일 이전(D-1까지) 종가로 하루 로그수익률의 평균·분산을 낸다.
   `insights/market_job.compute_snapshot`이 부르고, 결과는 시장 지표 파일에 함께 저장된다.
2. `kelly_weight(통계, 설정)` — 목표 비중 w = 배수 × f*, f* = 기대 초과수익 ÷ 분산. 0 ~ 상한으로 자른다.
3. `plan_rebalance(목표, 보유, 가격, 평가자산)` — 허용 폭을 벗어났을 때만 정수 주로 사거나 판다.

켈리 비중은 신호의 우위를 만들지 않는다. "사도 된다"고 판정된 뒤 얼마나 실을지만 정한다.
판단할 수 없으면(표본 부족, 분산 0, 비정상 값) 목표 비중은 0이고 `ok=False`다 — 사지 않는다.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import date
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, Decimal
from typing import Any

from toss_trader.config import KellyRule, RebalanceRule

TRADING_DAYS = 252
_WEIGHT_Q = Decimal("0.0001")


# ---------------------------------------------------------------- 1. 수익률 통계


@dataclass(frozen=True)
class ReturnStats:
    """하루 로그수익률의 평균·표본분산. `ok=False`면 쓸 수 없다(이유는 `reason`)."""

    ok: bool
    reason: str = ""
    n_mean: int = 0  # 평균에 쓴 표본 수
    n_var: int = 0  # 분산에 쓴 표본 수
    mean: float = 0.0
    var: float = 0.0
    as_of: str | None = None  # 마지막 종가의 날짜(판단일 전날)

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, data: Any) -> ReturnStats:
        """저장된 값을 읽는다. 형식이 다르거나 값이 비정상이면 `ok=False`."""
        if not isinstance(data, dict):
            return cls(False, "NO_STATS")
        try:
            s = cls(bool(data["ok"]), str(data.get("reason", "")), int(data["n_mean"]), int(data["n_var"]),
                    float(data["mean"]), float(data["var"]), data.get("as_of"))
        except (KeyError, TypeError, ValueError):
            return cls(False, "BAD_STATS")
        if s.ok and not (math.isfinite(s.mean) and math.isfinite(s.var) and s.var > 0 and s.n_var >= 2):
            return cls(False, "BAD_STATS")
        return s


def return_stats(closes: Sequence[Any], rule: KellyRule, *, as_of: date | None = None) -> ReturnStats:
    """종가(오래된 것부터, **판단일 이전까지만** 넘긴다)로 하루 로그수익률의 평균·분산을 낸다.

    평균은 최근 `mean_window_days`개, 분산은 최근 `var_window_days`개 수익률을 쓴다.
    수익률 표본이 `min_samples`나 `var_window_days`보다 적거나, 가격이 비정상이거나, 분산이 0이면 `ok=False`.
    """
    stamp = as_of.isoformat() if as_of else None
    try:
        px = [float(c) for c in closes]
    except (TypeError, ValueError):
        return ReturnStats(False, "BAD_PRICE", as_of=stamp)
    if any(not math.isfinite(p) or p <= 0 for p in px):
        return ReturnStats(False, "BAD_PRICE", as_of=stamp)
    rets = [math.log(px[i] / px[i - 1]) for i in range(1, len(px))]
    need = max(rule.min_samples, rule.var_window_days)
    if len(rets) < need:
        return ReturnStats(False, "INSUFFICIENT_SAMPLES", n_mean=len(rets), n_var=len(rets), as_of=stamp)
    for_mean = rets[-rule.mean_window_days:]
    for_var = rets[-rule.var_window_days:]
    mean = sum(for_mean) / len(for_mean)
    center = sum(for_var) / len(for_var)
    var = sum((r - center) ** 2 for r in for_var) / (len(for_var) - 1)
    if not (math.isfinite(mean) and math.isfinite(var)):
        return ReturnStats(False, "BAD_PRICE", as_of=stamp)
    if var <= 0:
        return ReturnStats(False, "ZERO_VARIANCE", len(for_mean), len(for_var), mean, 0.0, stamp)
    return ReturnStats(True, "", len(for_mean), len(for_var), mean, var, stamp)


# ---------------------------------------------------------------- 2. 켈리 목표 비중


@dataclass(frozen=True)
class KellyResult:
    """목표 비중과 그 계산에 쓴 값(근거 카드에 그대로 남긴다). 연 단위 값은 하루 값 × 252."""

    ok: bool  # False면 판단 불가: 목표 비중 0, 새로 사지 않는다
    weight: Decimal  # 0 ~ cap (비율)
    reason: str = ""  # ok=False일 때 이유, 또는 NEGATIVE_EDGE
    cap: Decimal = Decimal(0)
    multiplier: Decimal = Decimal(0)
    f_star: float | None = None  # 자르기 전 풀 켈리 비중
    sample_excess_annual: float | None = None  # 표본 평균 − 무위험 (축소 전)
    used_excess_annual: float | None = None  # 실제로 쓴 기대 초과수익
    excess_source: str = ""  # history | history_capped | forecast
    forecast_excess_annual: float | None = None
    vol_annual: float | None = None
    stats: ReturnStats | None = None


def kelly_weight(
    stats: ReturnStats, rule: KellyRule, *, cap_pct: Decimal, forecast_daily_log: float | None = None
) -> KellyResult:
    """w = multiplier × f*, f* = (기대 초과수익) ÷ (수익률 분산) — 연속 수익률 근사. 0 이상 상한 이하로 자른다.

    기대 초과수익(하루)
      표본 = (로그수익률 평균 + 분산/2) − 무위험/252      ← 분산/2는 로그 평균을 산술 평균으로 바꾸는 보정
      사용 = min(shrinkage × 표본, max_excess_return_pct/252)
      `forecast_daily_log`(예측 중앙값의 하루 로그수익률)를 주면, 그쪽이 더 낮을 때만 그 값을 쓴다.
    상한 = min(cap_pct, rule.max_weight_pct) — 1(100%)을 넘지 않으므로 레버리지가 없고, 0 미만(공매도)도 없다.
    """
    cap = (min(cap_pct, rule.max_weight_pct) / 100).quantize(_WEIGHT_Q, rounding=ROUND_DOWN)
    cap = max(min(cap, Decimal(1)), Decimal(0))
    zero = Decimal(0)
    if not stats.ok:
        return KellyResult(False, zero, stats.reason or "NO_STATS", cap, rule.multiplier, stats=stats)
    if not (math.isfinite(stats.mean) and math.isfinite(stats.var)) or stats.var <= 0:
        return KellyResult(False, zero, "ZERO_VARIANCE", cap, rule.multiplier, stats=stats)

    rf = float(rule.risk_free_pct) / 100 / TRADING_DAYS
    sample = stats.mean + stats.var / 2 - rf
    shrunk = float(rule.shrinkage) * sample
    limit = float(rule.max_excess_return_pct) / 100 / TRADING_DAYS
    used, source = (shrunk, "history") if shrunk <= limit else (limit, "history_capped")
    fc_excess = None
    if forecast_daily_log is not None:
        if not math.isfinite(forecast_daily_log):
            return KellyResult(False, zero, "BAD_FORECAST", cap, rule.multiplier, stats=stats)
        fc_excess = forecast_daily_log + stats.var / 2 - rf
        if fc_excess < used:
            used, source = fc_excess, "forecast"
    f_star = used / stats.var
    raw = float(rule.multiplier) * f_star
    if not math.isfinite(raw):
        return KellyResult(False, zero, "BAD_STATS", cap, rule.multiplier, stats=stats)
    weight = min(max(Decimal(str(raw)), zero), cap).quantize(_WEIGHT_Q, rounding=ROUND_DOWN)
    return KellyResult(
        True, weight, "NEGATIVE_EDGE" if raw <= 0 else "", cap, rule.multiplier, f_star,
        sample * TRADING_DAYS, used * TRADING_DAYS, source,
        None if fc_excess is None else fc_excess * TRADING_DAYS,
        math.sqrt(stats.var * TRADING_DAYS), stats,
    )


# ---------------------------------------------------------------- 3. 리밸런싱


@dataclass(frozen=True)
class RebalancePlan:
    action: str  # BUY | SELL | NONE
    qty: int  # 사거나 팔 주수 (NONE이면 0)
    reason: str  # REBALANCE_UP | REBALANCE_DOWN | EXIT_TO_ZERO | IN_BAND | SUB_SHARE | MIN_INTERVAL | MIN_TRADE | BAD_INPUT
    current_weight: Decimal
    target_weight: Decimal
    band: Decimal  # 실제로 적용한 허용 폭 = max(설정 폭, 한 주 비중)
    share_weight: Decimal  # 한 주가 평가자산에서 차지하는 비중
    target_qty: int  # 거래 뒤 보유 주수


def plan_rebalance(
    *,
    target_weight: Decimal,
    qty: int,
    price: int,
    equity: int,
    rule: RebalanceRule,
    today: date,
    last_trade: date | None,
    max_weight: Decimal = Decimal(1),
) -> RebalancePlan:
    """현재 비중(qty × price ÷ equity)이 목표에서 허용 폭 이상 벗어났을 때만 정수 주 거래를 낸다.

    - 허용 폭 = max(band_pct, 한 주 비중). 한 주 비중이 더 크면 한 주 미만의 차이로는 거래하지 않는다(SUB_SHARE).
    - 목표를 넘어가지 않는 최소한만 움직인다: 살 때는 floor(목표 주수), 팔 때는 ceil(목표 주수)
      (단, 팔고 난 비중이 `max_weight`를 넘지 않게). 그래서 거래 뒤에는 폭 안에 들어오고, 사고팔기를 되풀이하지 않는다.
    - 목표가 0이면 폭·간격·최소 금액과 관계없이 전량 판다(EXIT_TO_ZERO).
    - 늘리는 거래는 마지막 체결 뒤 `min_interval_days`(달력일)가 지나야 한다. 줄이는 거래는 기다리지 않는다.
    - 거래 금액이 `min_trade_krw`보다 작으면 하지 않는다.
    """
    zero = Decimal(0)

    def none(reason: str, cur: Decimal = zero, band: Decimal = zero, share: Decimal = zero) -> RebalancePlan:
        return RebalancePlan("NONE", 0, reason, cur, target_weight, band, share, qty)

    if price <= 0 or equity <= 0 or qty < 0 or not zero <= target_weight <= Decimal(1) or not zero < max_weight <= 1:
        return none("BAD_INPUT")
    share = Decimal(price) / Decimal(equity)
    cur = Decimal(qty * price) / Decimal(equity)
    band = max(rule.band_pct / 100, share)
    if target_weight == 0:
        if qty > 0:
            return RebalancePlan("SELL", qty, "EXIT_TO_ZERO", cur, target_weight, band, share, 0)
        return none("IN_BAND", cur, band, share)
    gap = target_weight - cur
    if abs(gap) < band:  # 폭이 한 주 비중으로 정해진 경우(작은 계좌)는 SUB_SHARE로 구분해 남긴다
        return none("SUB_SHARE" if share > rule.band_pct / 100 else "IN_BAND", cur, band, share)
    ideal = target_weight * Decimal(equity) / Decimal(price)
    if gap > 0:
        target_qty = int(ideal.to_integral_value(rounding=ROUND_FLOOR))
    else:
        ceiling = int((max_weight * Decimal(equity) / Decimal(price)).to_integral_value(rounding=ROUND_FLOOR))
        target_qty = min(int(ideal.to_integral_value(rounding=ROUND_CEILING)), ceiling)
    delta = target_qty - qty
    if delta == 0 or (delta > 0) != (gap > 0):
        return none("SUB_SHARE", cur, band, share)
    if abs(delta) * price < rule.min_trade_krw:
        return none("MIN_TRADE", cur, band, share)
    if delta > 0:
        if last_trade is not None and (today - last_trade).days < rule.min_interval_days:
            return none("MIN_INTERVAL", cur, band, share)
        return RebalancePlan("BUY", delta, "REBALANCE_UP", cur, target_weight, band, share, target_qty)
    return RebalancePlan("SELL", -delta, "REBALANCE_DOWN", cur, target_weight, band, share, target_qty)
