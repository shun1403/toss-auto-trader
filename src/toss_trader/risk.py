"""독립 위험 게이트 (계획서 7절, Task 4).

`ApprovedOrder`를 만들 수 있는 유일한 지점이다. 실행기는 `ApprovedOrder`만 받는다.

- 검사 ①~⑯을 모두 돌리고 실패 사유를 전부 기록한다(첫 실패에서 멈추지 않음).
- 데이터가 없거나(None) 검사 중 예외가 나면 거부한다(fail closed).
- 매수만 막는 조건(유의사항, 일일 손실, 대사 실패 등)과 모든 신규 주문을 막는 조건
  (관찰 모드, 킬 스위치, HALT_ALL, 최고점 대비 손실, 거래정지)을 구분한다.
- `ApprovedOrder`는 불변이고 60초 뒤 무효다. 승인 모드에서는 승인 시점에 다시 평가한다.
"""

from __future__ import annotations

import json
import weakref
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any

from toss_trader.config import Mode, RiskConfig
from toss_trader.money import estimate_commission, is_valid_tick

APPROVAL_TTL = timedelta(seconds=60)
MAX_CLOCK_SKEW_SEC = 2.0
MAX_CONSECUTIVE_API_ERRORS = 3
ALLOWED_LISTING_STATUS = {None, "LISTED", "NORMAL", "ACTIVE"}
PATH_CHECK_MAX_PRICE_RATIO = Decimal("0.90")


class HaltState(StrEnum):
    NONE = "NONE"
    HALT_BUY_TODAY = "HALT_BUY_TODAY"
    HALT_BUY = "HALT_BUY"
    HALT_ALL = "HALT_ALL"


class Reject(StrEnum):
    MODE_OBSERVE = "MODE_OBSERVE"
    LIVE_TRADING_DISABLED = "LIVE_TRADING_DISABLED"
    KILL_SWITCH = "KILL_SWITCH"
    HALT_ALL = "HALT_ALL"
    HALT_BUY = "HALT_BUY"
    RECONCILIATION = "RECONCILIATION"
    UNKNOWN_ORDER = "UNKNOWN_ORDER"
    API_ERRORS = "API_ERRORS"
    API_FORBIDDEN = "API_FORBIDDEN"
    IP_CHANGED = "IP_CHANGED"
    CLOCK_SKEW = "CLOCK_SKEW"
    OUTSIDE_WINDOW = "OUTSIDE_WINDOW"
    MARKET_CLOSED = "MARKET_CLOSED"
    MARKET_CALENDAR_UNKNOWN = "MARKET_CALENDAR_UNKNOWN"
    PRICE_MISSING = "PRICE_MISSING"
    PRICE_STALE = "PRICE_STALE"
    NOT_WHITELISTED = "NOT_WHITELISTED"
    SECURITY_INFO_MISSING = "SECURITY_INFO_MISSING"
    SECURITY_TYPE = "SECURITY_TYPE"
    LEVERAGE = "LEVERAGE"
    LISTING_STATUS = "LISTING_STATUS"
    TRADING_SUSPENDED = "TRADING_SUSPENDED"
    LIQUIDATION = "LIQUIDATION"
    BUY_WARNING = "BUY_WARNING"
    WARNINGS_UNKNOWN = "WARNINGS_UNKNOWN"
    INVALID_SIDE = "INVALID_SIDE"
    SELLABLE_QTY = "SELLABLE_QTY"
    ORDER_TYPE = "ORDER_TYPE"
    QUANTITY = "QUANTITY"
    TICK_SIZE = "TICK_SIZE"
    PRICE_LIMIT = "PRICE_LIMIT"
    PRICE_DEVIATION = "PRICE_DEVIATION"
    COMMISSION_UNKNOWN = "COMMISSION_UNKNOWN"
    BUDGET = "BUDGET"
    CASH_RESERVE = "CASH_RESERVE"
    MAX_SYMBOLS = "MAX_SYMBOLS"
    DAILY_LOSS = "DAILY_LOSS"
    DRAWDOWN = "DRAWDOWN"
    OPEN_BUY_ORDERS = "OPEN_BUY_ORDERS"
    OPPOSITE_PENDING = "OPPOSITE_PENDING"
    MAX_ORDERS_PER_DAY = "MAX_ORDERS_PER_DAY"
    ORDER_RATE = "ORDER_RATE"
    DOSSIER = "DOSSIER"
    PATH_CHECK = "PATH_CHECK"
    CHECK_ERROR = "CHECK_ERROR"


# ---------------------------------------------------------------- 입력


@dataclass(frozen=True)
class OrderRequest:
    symbol: str
    side: str
    qty: Any
    limit_price: Any
    order_type: str = "LIMIT"
    intent_id: str = ""
    path_check: bool = False  # Task 16-1: 체결되지 않을 가격의 1주 매수 → 즉시 취소


@dataclass(frozen=True)
class SecurityState:
    security_type: str | None
    leverage_factor: Decimal | None
    trading_suspended: bool
    liquidation_trading: bool
    listing_status: str | None


@dataclass(frozen=True)
class SystemHealth:
    reconciliation_ok: bool = True
    unknown_orders: int = 0
    consecutive_api_errors: int = 0
    forbidden: bool = False
    ip_changed: bool = False
    clock_skew_sec: float | None = 0.0


@dataclass(frozen=True)
class DossierRef:
    dossier_id: int
    symbol: str
    decision: str
    decided_at: datetime


@dataclass(frozen=True)
class RiskContext:
    """판단 시점의 스냅샷. 값을 모르면 None으로 둔다(→ 거부)."""

    mode: Mode
    live_trading: bool
    kill_active: bool
    halt_state: HaltState
    now: datetime
    market_open_today: bool | None
    price: int | None
    price_at: datetime | None
    security: SecurityState | None
    warnings: list[str] | None
    price_limits: tuple[int, int] | None
    commission_rate: Decimal | None
    strategy_cash: int | None
    broker_cash_buying_power: int | None
    buy_budget: int | None
    position_qty: int | None
    sellable_qty: int | None
    held_symbols: list[str]
    realized_pnl_today: int | None
    equity: int | None
    peak_equity: int | None
    open_orders: list[tuple[str, str]]
    orders_today: int
    order_attempts_last_minute: int
    system: SystemHealth = field(default_factory=SystemHealth)
    dossier: DossierRef | None = None


# ---------------------------------------------------------------- 출력

_MINT = object()
_ISSUED: weakref.WeakSet[ApprovedOrder] = weakref.WeakSet()


class ApprovalExpiredError(RuntimeError):
    pass


class ApprovedOrder:
    """위험 게이트를 통과한 주문. `risk.evaluate()` 밖에서는 만들 수 없다."""

    __slots__ = (
        "intent_id",
        "symbol",
        "side",
        "qty",
        "limit_price",
        "estimated_cost_krw",
        "approved_at",
        "dossier_id",
        "__weakref__",
    )

    def __init__(
        self,
        _mint: object,
        intent_id: str,
        symbol: str,
        side: str,
        qty: int,
        limit_price: int,
        estimated_cost_krw: int,
        approved_at: datetime,
        dossier_id: int | None,
    ):
        if _mint is not _MINT:
            raise PermissionError("ApprovedOrder는 risk.evaluate()에서만 만들 수 있다")
        values = dict(
            intent_id=intent_id,
            symbol=symbol,
            side=side,
            qty=qty,
            limit_price=limit_price,
            estimated_cost_krw=estimated_cost_krw,
            approved_at=approved_at,
            dossier_id=dossier_id,
        )
        for k, v in values.items():
            object.__setattr__(self, k, v)
        _ISSUED.add(self)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("ApprovedOrder는 불변이다")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("ApprovedOrder는 불변이다")

    def __copy__(self) -> ApprovedOrder:
        raise TypeError("ApprovedOrder는 복사할 수 없다")

    def __deepcopy__(self, memo: Any) -> ApprovedOrder:
        raise TypeError("ApprovedOrder는 복사할 수 없다")

    def __reduce_ex__(self, protocol: Any) -> Any:
        raise TypeError("ApprovedOrder는 직렬화할 수 없다")

    @property
    def expires_at(self) -> datetime:
        return self.approved_at + APPROVAL_TTL

    def is_valid(self, now: datetime) -> bool:
        return self.approved_at <= now < self.expires_at

    def ensure_valid(self, now: datetime) -> None:
        if not is_genuine(self):
            raise PermissionError("위험 게이트가 발급하지 않은 ApprovedOrder")
        if not self.is_valid(now):
            raise ApprovalExpiredError(f"ApprovedOrder 만료: intent={self.intent_id}")

    def __repr__(self) -> str:
        return (
            f"ApprovedOrder(intent={self.intent_id}, {self.side} {self.symbol} {self.qty}@{self.limit_price}, "
            f"approved_at={self.approved_at.isoformat()})"
        )


def is_genuine(order: object) -> bool:
    return type(order) is ApprovedOrder and order in _ISSUED


@dataclass(frozen=True)
class RiskResult:
    approved: bool
    rejects: list[Reject]
    details: dict[str, str]
    order: ApprovedOrder | None

    def to_json(self) -> str:
        return json.dumps(
            {"approved": self.approved, "rejects": [r.value for r in self.rejects], "details": self.details},
            ensure_ascii=False,
        )


# ---------------------------------------------------------------- 평가


class _Collector:
    def __init__(self) -> None:
        self.rejects: list[Reject] = []
        self.details: dict[str, str] = {}

    def fail(self, code: Reject, detail: str = "") -> None:
        if code not in self.rejects:
            self.rejects.append(code)
        if detail:
            self.details.setdefault(code.value, detail)


def evaluate(req: OrderRequest, ctx: RiskContext, risk: RiskConfig) -> RiskResult:
    """주문 요청을 검사한다. 모두 통과하면 `ApprovedOrder`를 발급한다."""
    out = _Collector()
    is_buy = req.side == "BUY"
    checks: list[Callable[[OrderRequest, RiskContext, RiskConfig, _Collector, bool], None]] = [
        _check_mode,
        _check_halt,
        _check_window,
        _check_price_freshness,
        _check_security,
        _check_warnings,
        _check_side,
        _check_order_shape,
        _check_cost,
        _check_holdings,
        _check_daily_loss,
        _check_drawdown,
        _check_open_orders,
        _check_dossier,
        _check_path_check,
    ]
    for check in checks:
        try:
            check(req, ctx, risk, out, is_buy)
        except Exception as e:  # fail closed
            out.fail(Reject.CHECK_ERROR, f"{check.__name__}: {type(e).__name__}: {e}")

    if out.rejects:
        return RiskResult(False, out.rejects, out.details, None)
    commission = estimate_commission(req.qty * req.limit_price, ctx.commission_rate)  # type: ignore[arg-type]
    order = ApprovedOrder(
        _MINT,
        req.intent_id,
        req.symbol,
        req.side,
        req.qty,
        req.limit_price,
        req.qty * req.limit_price + commission,
        ctx.now,
        ctx.dossier.dossier_id if ctx.dossier else None,
    )
    return RiskResult(True, [], {}, order)


# ① 모드·LIVE_TRADING
def _check_mode(req, ctx, risk, out, is_buy):
    if ctx.mode is Mode.OBSERVE:
        out.fail(Reject.MODE_OBSERVE, "관찰 모드에서는 주문하지 않는다")
    elif ctx.mode in (Mode.APPROVE, Mode.AUTO) and not ctx.live_trading:
        out.fail(Reject.LIVE_TRADING_DISABLED, f"{ctx.mode.value} 모드인데 live_trading=false")


# ② 킬 스위치·halt·시스템 상태 (7.3 fail closed)
def _check_halt(req, ctx, risk, out, is_buy):
    if ctx.kill_active:
        out.fail(Reject.KILL_SWITCH)
    if ctx.halt_state is HaltState.HALT_ALL:
        out.fail(Reject.HALT_ALL)
    if not is_buy:
        return
    if ctx.halt_state in (HaltState.HALT_BUY, HaltState.HALT_BUY_TODAY):
        out.fail(Reject.HALT_BUY, ctx.halt_state.value)
    s = ctx.system
    if not s.reconciliation_ok:
        out.fail(Reject.RECONCILIATION)
    if s.unknown_orders > 0:
        out.fail(Reject.UNKNOWN_ORDER, f"{s.unknown_orders}건")
    if s.consecutive_api_errors >= MAX_CONSECUTIVE_API_ERRORS:
        out.fail(Reject.API_ERRORS, f"연속 {s.consecutive_api_errors}회")
    if s.forbidden:
        out.fail(Reject.API_FORBIDDEN)
    if s.ip_changed:
        out.fail(Reject.IP_CHANGED)
    if s.clock_skew_sec is None or abs(s.clock_skew_sec) > MAX_CLOCK_SKEW_SEC:
        out.fail(Reject.CLOCK_SKEW, f"{s.clock_skew_sec}")


# ③ 거래 시간창·장 운영일
def _check_window(req, ctx, risk, out, is_buy):
    if ctx.now.tzinfo is None:
        raise ValueError("now는 시간대가 있어야 한다")
    t = ctx.now.timetz().replace(tzinfo=None)
    if not (risk.trading_window_start <= t <= risk.trading_window_end):
        out.fail(Reject.OUTSIDE_WINDOW, t.isoformat())
    if ctx.market_open_today is None:
        out.fail(Reject.MARKET_CALENDAR_UNKNOWN)
    elif not ctx.market_open_today:
        out.fail(Reject.MARKET_CLOSED)


# ④ 시세 최신성
def _check_price_freshness(req, ctx, risk, out, is_buy):
    if ctx.price is None or ctx.price_at is None:
        out.fail(Reject.PRICE_MISSING)
        return
    age = (ctx.now - ctx.price_at).total_seconds()
    if age > risk.price_max_age_sec or age < -MAX_CLOCK_SKEW_SEC:
        out.fail(Reject.PRICE_STALE, f"{age:.1f}s")


# ⑤ 화이트리스트·종목 상태
def _check_security(req, ctx, risk, out, is_buy):
    if is_buy and req.symbol not in risk.whitelist:
        out.fail(Reject.NOT_WHITELISTED, req.symbol)
    sec = ctx.security
    if sec is None:
        out.fail(Reject.SECURITY_INFO_MISSING)
        return
    if sec.trading_suspended:
        out.fail(Reject.TRADING_SUSPENDED)
    if not is_buy:
        return
    if sec.security_type not in risk.allowed_security_types:
        out.fail(Reject.SECURITY_TYPE, f"{sec.security_type}")
    if sec.leverage_factor not in risk.allowed_leverage_factor:
        out.fail(Reject.LEVERAGE, f"{sec.leverage_factor}")
    if sec.liquidation_trading:
        out.fail(Reject.LIQUIDATION)
    if sec.listing_status not in ALLOWED_LISTING_STATUS:
        out.fail(Reject.LISTING_STATUS, f"{sec.listing_status}")


# ⑥ 매수 유의사항
def _check_warnings(req, ctx, risk, out, is_buy):
    if not is_buy:
        return
    if ctx.warnings is None:
        out.fail(Reject.WARNINGS_UNKNOWN)
        return
    warnings = list(ctx.warnings)
    if warnings:
        out.fail(Reject.BUY_WARNING, ", ".join(map(str, warnings)))


# ⑦ 방향·매도 가능 수량
def _check_side(req, ctx, risk, out, is_buy):
    if req.side not in ("BUY", "SELL"):
        out.fail(Reject.INVALID_SIDE, f"{req.side}")
        return
    if req.side == "SELL":
        if ctx.sellable_qty is None or ctx.position_qty is None:
            out.fail(Reject.SELLABLE_QTY, "매도 가능 수량 모름")
        elif _is_int(req.qty) and req.qty > min(ctx.sellable_qty, ctx.position_qty):
            out.fail(Reject.SELLABLE_QTY, f"요청 {req.qty} > 가능 {min(ctx.sellable_qty, ctx.position_qty)}")


# ⑧ LIMIT, 정수 수량, 호가 단위, 상·하한가, 현재가 괴리
def _check_order_shape(req, ctx, risk, out, is_buy):
    if req.order_type not in risk.allowed_order_types:
        out.fail(Reject.ORDER_TYPE, f"{req.order_type}")
    if not _is_int(req.qty) or req.qty < 1:
        out.fail(Reject.QUANTITY, f"{req.qty!r}")
    if not _is_int(req.limit_price) or not is_valid_tick(req.limit_price, is_etf=True):
        out.fail(Reject.TICK_SIZE, f"{req.limit_price!r}")
        return
    if ctx.price_limits is None:
        out.fail(Reject.PRICE_LIMIT, "상·하한가 모름")
    else:
        lower, upper = ctx.price_limits
        if not lower <= req.limit_price <= upper:
            out.fail(Reject.PRICE_LIMIT, f"{req.limit_price} ∉ [{lower}, {upper}]")
    if ctx.price and not req.path_check:
        deviation = abs(Decimal(req.limit_price - ctx.price)) / Decimal(ctx.price) * 100
        if deviation > risk.limit_price_max_deviation_pct:
            out.fail(Reject.PRICE_DEVIATION, f"{deviation:.2f}%")


# ⑨ 수수료 포함 원가 ⑩ buy_budget ⑪ 현금 예비금
def _check_cost(req, ctx, risk, out, is_buy):
    if ctx.commission_rate is None:
        out.fail(Reject.COMMISSION_UNKNOWN)
        return
    if not is_buy or not (_is_int(req.qty) and _is_int(req.limit_price)):
        return
    cost = req.qty * req.limit_price + estimate_commission(req.qty * req.limit_price, ctx.commission_rate)
    if ctx.buy_budget is None or cost > ctx.buy_budget:
        out.fail(Reject.BUDGET, f"원가 {cost} > 예산 {ctx.buy_budget}")
    if ctx.broker_cash_buying_power is None or ctx.strategy_cash is None:
        out.fail(Reject.CASH_RESERVE, "현금 정보 모름")
    else:
        remaining = min(ctx.broker_cash_buying_power, ctx.strategy_cash) - cost
        if remaining < risk.cash_reserve_krw:
            out.fail(Reject.CASH_RESERVE, f"주문 후 현금 {remaining} < 예비금 {risk.cash_reserve_krw}")


# ⑫ 보유 종목 수
def _check_holdings(req, ctx, risk, out, is_buy):
    if is_buy and req.symbol not in ctx.held_symbols and len(set(ctx.held_symbols)) >= risk.max_symbols_held:
        out.fail(Reject.MAX_SYMBOLS, f"보유 {sorted(set(ctx.held_symbols))}")


# ⑬ 일일 손실 (확정 기준)
def _check_daily_loss(req, ctx, risk, out, is_buy):
    if not is_buy:
        return
    limit = risk.daily_loss_limit_krw(ctx.peak_equity or risk.initial_capital_krw)
    if ctx.realized_pnl_today is None or ctx.realized_pnl_today <= -limit:
        out.fail(Reject.DAILY_LOSS, f"{ctx.realized_pnl_today} (한도 {limit})")


# ⑭ 최고점 대비 손실 (평가 기준) — 위반 시 전체 중지
def _check_drawdown(req, ctx, risk, out, is_buy):
    if ctx.equity is None or ctx.peak_equity is None:
        out.fail(Reject.DRAWDOWN, "평가금액 모름")
        return
    limit = risk.drawdown_limit_krw(ctx.peak_equity)
    if ctx.peak_equity - ctx.equity >= limit:
        out.fail(Reject.DRAWDOWN, f"낙폭 {ctx.peak_equity - ctx.equity} (한도 {limit})")


# ⑮ 미체결 매수 수·반대 방향 미체결·일일 주문 수·분당 시도
def _check_open_orders(req, ctx, risk, out, is_buy):
    if is_buy and sum(1 for _, side in ctx.open_orders if side == "BUY") >= risk.max_open_buy_orders:
        out.fail(Reject.OPEN_BUY_ORDERS)
    opposite = "SELL" if is_buy else "BUY"
    if any(sym == req.symbol and side == opposite for sym, side in ctx.open_orders):
        out.fail(Reject.OPPOSITE_PENDING)
    if ctx.orders_today >= risk.max_orders_per_day:
        out.fail(Reject.MAX_ORDERS_PER_DAY, f"{ctx.orders_today}")
    if ctx.order_attempts_last_minute >= risk.max_order_attempts_per_minute:
        out.fail(Reject.ORDER_RATE, f"{ctx.order_attempts_last_minute}")


# ⑯ 근거 카드 (매수 시)
def _check_dossier(req, ctx, risk, out, is_buy):
    if not is_buy or req.path_check:
        return
    d = ctx.dossier
    if d is None:
        out.fail(Reject.DOSSIER, "근거 카드 없음")
    elif d.decision != "BUY" or d.symbol != req.symbol:
        out.fail(Reject.DOSSIER, f"근거 카드 판단 {d.decision} {d.symbol}")
    elif d.decided_at.date() != ctx.now.date() or d.decided_at > ctx.now:
        out.fail(Reject.DOSSIER, f"근거 카드 시각 {d.decided_at.isoformat()}")


# 경로 점검 전용: 매수 1주, 지정가 ≤ 현재가 × 90% (체결되지 않을 가격). 실거래 모드에서만 의미가 있다.
def _check_path_check(req, ctx, risk, out, is_buy):
    if not req.path_check:
        return
    if not is_buy or req.qty != 1:
        out.fail(Reject.PATH_CHECK, "경로 점검은 매수 1주만")
    if not ctx.price or Decimal(req.limit_price) > Decimal(ctx.price) * PATH_CHECK_MAX_PRICE_RATIO:
        out.fail(Reject.PATH_CHECK, f"경로 점검 지정가는 현재가의 {PATH_CHECK_MAX_PRICE_RATIO:.0%} 이하여야 함")


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)
