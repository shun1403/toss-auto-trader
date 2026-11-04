import copy
import dataclasses
import pickle
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from toss_trader.config import Mode, RiskConfig
from toss_trader.execution import Executor
from toss_trader.risk import (
    ApprovedOrder,
    ApprovalExpiredError,
    DossierRef,
    HaltState,
    OrderRequest,
    Reject,
    RiskContext,
    SecurityState,
    SystemHealth,
    evaluate,
)

KST = ZoneInfo("Asia/Seoul")
NOW = datetime(2026, 11, 3, 15, 0, 5, tzinfo=KST)
RISK = RiskConfig()


def buy_req(**kw):
    base = dict(symbol="496080", side="BUY", qty=2, limit_price=26_105, order_type="LIMIT", intent_id="i-1")
    base.update(kw)
    return OrderRequest(**base)


def sell_req(**kw):
    return buy_req(side="SELL", **kw)


def ctx(**kw):
    base = dict(
        mode=Mode.PAPER,
        live_trading=False,
        kill_active=False,
        halt_state=HaltState.NONE,
        now=NOW,
        market_open_today=True,
        price=26_100,
        price_at=NOW - timedelta(seconds=3),
        security=SecurityState(security_type="ETF", leverage_factor=None, trading_suspended=False,
                               liquidation_trading=False, listing_status=None),
        warnings=[],
        price_limits=(18_270, 33_930),
        commission_rate=Decimal("0.00015"),
        strategy_cash=100_000,
        broker_cash_buying_power=100_000,
        buy_budget=80_000,
        position_qty=0,
        sellable_qty=0,
        held_symbols=[],
        realized_pnl_today=0,
        equity=100_000,
        peak_equity=100_000,
        open_orders=[],
        orders_today=0,
        order_attempts_last_minute=0,
        system=SystemHealth(),
        dossier=DossierRef(dossier_id=7, symbol="496080", decision="BUY", decided_at=NOW - timedelta(seconds=5)),
    )
    base.update(kw)
    return RiskContext(**base)


def holding_ctx(**kw):
    base = dict(position_qty=3, sellable_qty=3, held_symbols=["496080"], dossier=None)
    base.update(kw)
    return ctx(**base)


def test_baseline_buy_passes():
    result = evaluate(buy_req(), ctx(), RISK)
    assert result.approved, result.rejects
    assert isinstance(result.order, ApprovedOrder)
    assert result.order.symbol == "496080" and result.order.qty == 2
    assert result.order.estimated_cost_krw == 2 * 26_105 + 8


def test_baseline_sell_passes():
    result = evaluate(sell_req(qty=3, limit_price=26_095), holding_ctx(), RISK)
    assert result.approved, result.rejects


REJECT_CASES = [
    # ① 모드·LIVE_TRADING
    ("observe_mode", buy_req(), dict(mode=Mode.OBSERVE), Reject.MODE_OBSERVE),
    ("approve_without_live", buy_req(), dict(mode=Mode.APPROVE, live_trading=False), Reject.LIVE_TRADING_DISABLED),
    ("auto_without_live", buy_req(), dict(mode=Mode.AUTO, live_trading=False), Reject.LIVE_TRADING_DISABLED),
    # ② 킬 스위치·halt·시스템 상태
    ("kill", buy_req(), dict(kill_active=True), Reject.KILL_SWITCH),
    ("halt_all", buy_req(), dict(halt_state=HaltState.HALT_ALL), Reject.HALT_ALL),
    ("halt_buy", buy_req(), dict(halt_state=HaltState.HALT_BUY), Reject.HALT_BUY),
    ("halt_buy_today", buy_req(), dict(halt_state=HaltState.HALT_BUY_TODAY), Reject.HALT_BUY),
    ("recon_fail", buy_req(), dict(system=SystemHealth(reconciliation_ok=False)), Reject.RECONCILIATION),
    ("unknown_order", buy_req(), dict(system=SystemHealth(unknown_orders=1)), Reject.UNKNOWN_ORDER),
    ("api_errors", buy_req(), dict(system=SystemHealth(consecutive_api_errors=3)), Reject.API_ERRORS),
    ("forbidden", buy_req(), dict(system=SystemHealth(forbidden=True)), Reject.API_FORBIDDEN),
    ("ip_changed", buy_req(), dict(system=SystemHealth(ip_changed=True)), Reject.IP_CHANGED),
    ("clock_skew", buy_req(), dict(system=SystemHealth(clock_skew_sec=-5.5)), Reject.CLOCK_SKEW),
    ("clock_unknown", buy_req(), dict(system=SystemHealth(clock_skew_sec=None)), Reject.CLOCK_SKEW),
    # ③ 거래 시간창·장 운영일
    ("before_window", buy_req(), dict(now=NOW.replace(hour=9, minute=9, second=59)), Reject.OUTSIDE_WINDOW),
    ("after_window", buy_req(), dict(now=NOW.replace(hour=15, minute=15, second=1)), Reject.OUTSIDE_WINDOW),
    ("holiday", buy_req(), dict(market_open_today=False), Reject.MARKET_CLOSED),
    ("calendar_unknown", buy_req(), dict(market_open_today=None), Reject.MARKET_CALENDAR_UNKNOWN),
    ("naive_time", buy_req(), dict(now=NOW.replace(tzinfo=None)), Reject.CHECK_ERROR),
    # ④ 시세 최신성
    ("stale_price", buy_req(), dict(price_at=NOW - timedelta(seconds=16)), Reject.PRICE_STALE),
    ("no_price", buy_req(), dict(price=None), Reject.PRICE_MISSING),
    ("no_price_time", buy_req(), dict(price_at=None), Reject.PRICE_MISSING),
    # ⑤ 화이트리스트·종목 상태
    ("not_whitelisted", buy_req(symbol="005930"), dict(dossier=DossierRef(7, "005930", "BUY", NOW)), Reject.NOT_WHITELISTED),
    ("not_etf", buy_req(), dict(security=SecurityState("STOCK", None, False, False, None)), Reject.SECURITY_TYPE),
    ("leveraged", buy_req(), dict(security=SecurityState("ETF", Decimal("2.0"), False, False, None)), Reject.LEVERAGE),
    ("inverse", buy_req(), dict(security=SecurityState("ETF", Decimal("-1.0"), False, False, None)), Reject.LEVERAGE),
    ("suspended", buy_req(), dict(security=SecurityState("ETF", None, True, False, None)), Reject.TRADING_SUSPENDED),
    ("liquidation", buy_req(), dict(security=SecurityState("ETF", None, False, True, None)), Reject.LIQUIDATION),
    ("delisting", buy_req(), dict(security=SecurityState("ETF", None, False, False, "DELISTING")), Reject.LISTING_STATUS),
    ("no_security_info", buy_req(), dict(security=None), Reject.SECURITY_INFO_MISSING),
    # ⑥ 매수 유의사항
    ("warning", buy_req(), dict(warnings=["투자경고"]), Reject.BUY_WARNING),
    ("warnings_unknown", buy_req(), dict(warnings=None), Reject.WARNINGS_UNKNOWN),
    # ⑦ 방향·매도 가능 수량
    ("bad_side", buy_req(side="SHORT"), dict(), Reject.INVALID_SIDE),
    ("sell_over_broker", sell_req(qty=3), dict(position_qty=3, sellable_qty=2, held_symbols=["496080"], dossier=None), Reject.SELLABLE_QTY),
    ("sell_over_ledger", sell_req(qty=3), dict(position_qty=2, sellable_qty=3, held_symbols=["496080"], dossier=None), Reject.SELLABLE_QTY),
    ("sell_unknown_sellable", sell_req(qty=1), dict(position_qty=3, sellable_qty=None, held_symbols=["496080"], dossier=None), Reject.SELLABLE_QTY),
    # ⑧ 주문 형식·가격
    ("market_order", buy_req(order_type="MARKET"), dict(), Reject.ORDER_TYPE),
    ("zero_qty", buy_req(qty=0), dict(), Reject.QUANTITY),
    ("float_qty", buy_req(qty=1.5), dict(), Reject.QUANTITY),
    ("bool_qty", buy_req(qty=True), dict(), Reject.QUANTITY),
    ("bad_tick", buy_req(limit_price=26_103), dict(), Reject.TICK_SIZE),
    ("over_upper", buy_req(limit_price=33_935), dict(price=33_900), Reject.PRICE_LIMIT),
    ("under_lower", sell_req(qty=1, limit_price=18_265), dict(position_qty=3, sellable_qty=3, held_symbols=["496080"], dossier=None, price=18_270), Reject.PRICE_LIMIT),
    ("limits_unknown", buy_req(), dict(price_limits=None), Reject.PRICE_LIMIT),
    ("deviation", buy_req(limit_price=26_400), dict(), Reject.PRICE_DEVIATION),
    ("non_int_price", buy_req(limit_price=Decimal("26105.5")), dict(), Reject.TICK_SIZE),
    # ⑨ 수수료 포함 원가
    ("no_commission", buy_req(), dict(commission_rate=None), Reject.COMMISSION_UNKNOWN),
    # ⑩ buy_budget
    ("over_budget", buy_req(qty=3), dict(buy_budget=78_000), Reject.BUDGET),
    ("budget_unknown", buy_req(), dict(buy_budget=None), Reject.BUDGET),
    # ⑪ 현금 예비금
    ("reserve_broker", buy_req(), dict(broker_cash_buying_power=60_000), Reject.CASH_RESERVE),
    ("reserve_strategy", buy_req(), dict(strategy_cash=60_000), Reject.CASH_RESERVE),
    ("reserve_unknown", buy_req(), dict(broker_cash_buying_power=None), Reject.CASH_RESERVE),
    # ⑫ 보유 종목 수
    ("max_symbols", buy_req(), dict(held_symbols=["495050"]), Reject.MAX_SYMBOLS),
    # ⑬ 일일 손실
    ("daily_loss", buy_req(), dict(realized_pnl_today=-2_000), Reject.DAILY_LOSS),
    # ⑭ 최고점 대비 손실
    ("drawdown", buy_req(), dict(equity=95_000, peak_equity=100_000), Reject.DRAWDOWN),
    ("drawdown_sell", sell_req(qty=1), dict(equity=95_000, peak_equity=100_000, position_qty=3, sellable_qty=3, held_symbols=["496080"], dossier=None), Reject.DRAWDOWN),
    ("equity_unknown", buy_req(), dict(equity=None), Reject.DRAWDOWN),
    # ⑮ 미체결·반대 방향·일일 주문 수·분당 시도
    ("open_buy", buy_req(), dict(open_orders=[("496080", "BUY")]), Reject.OPEN_BUY_ORDERS),
    ("opposite", buy_req(), dict(open_orders=[("496080", "SELL")]), Reject.OPPOSITE_PENDING),
    ("orders_today", buy_req(), dict(orders_today=20), Reject.MAX_ORDERS_PER_DAY),
    ("attempts_per_min", buy_req(), dict(order_attempts_last_minute=3), Reject.ORDER_RATE),
    # ⑯ 근거 카드
    ("no_dossier", buy_req(), dict(dossier=None), Reject.DOSSIER),
    ("dossier_hold", buy_req(), dict(dossier=DossierRef(7, "496080", "HOLD", NOW)), Reject.DOSSIER),
    ("dossier_other_symbol", buy_req(), dict(dossier=DossierRef(7, "495050", "BUY", NOW)), Reject.DOSSIER),
    ("dossier_old", buy_req(), dict(dossier=DossierRef(7, "496080", "BUY", NOW - timedelta(days=1))), Reject.DOSSIER),
]


@pytest.mark.parametrize(("name", "req", "overrides", "code"), REJECT_CASES, ids=[c[0] for c in REJECT_CASES])
def test_reject_rules(name, req, overrides, code):
    result = evaluate(req, ctx(**overrides), RISK)
    assert not result.approved
    assert result.order is None
    assert code in result.rejects, result.rejects


def test_at_least_twenty_reject_rules():
    assert len({c[3] for c in REJECT_CASES}) >= 20


@pytest.mark.parametrize(
    "overrides",
    [
        dict(halt_state=HaltState.HALT_BUY),
        dict(halt_state=HaltState.HALT_BUY_TODAY),
        dict(system=SystemHealth(reconciliation_ok=False)),
        dict(system=SystemHealth(ip_changed=True)),
        dict(warnings=["투자경고"]),
        dict(realized_pnl_today=-5_000),
        dict(buy_budget=0),
        dict(security=SecurityState("ETF", None, False, True, None)),  # 정리매매여도 매도는 허용
    ],
)
def test_sell_allowed_when_only_buys_blocked(overrides):
    result = evaluate(sell_req(qty=3, limit_price=26_095), holding_ctx(**overrides), RISK)
    assert result.approved, result.rejects


@pytest.mark.parametrize(
    "overrides",
    [dict(kill_active=True), dict(halt_state=HaltState.HALT_ALL), dict(mode=Mode.OBSERVE)],
)
def test_sell_blocked_by_kill_or_halt_all(overrides):
    assert not evaluate(sell_req(qty=3, limit_price=26_095), holding_ctx(**overrides), RISK).approved


def test_window_boundaries_inclusive():
    assert evaluate(buy_req(), ctx(now=NOW.replace(hour=9, minute=10, second=0),
                                  price_at=NOW.replace(hour=9, minute=10, second=0),
                                  dossier=DossierRef(7, "496080", "BUY", NOW.replace(hour=9, minute=10, second=0))), RISK).approved
    assert evaluate(buy_req(), ctx(now=NOW.replace(hour=15, minute=15, second=0),
                                  price_at=NOW.replace(hour=15, minute=14, second=58)), RISK).approved


def test_live_modes_pass_gate_when_enabled():
    assert evaluate(buy_req(), ctx(mode=Mode.APPROVE, live_trading=True), RISK).approved


def test_daily_loss_just_below_limit_passes():
    assert evaluate(buy_req(), ctx(realized_pnl_today=-1_999), RISK).approved


def test_exception_inside_check_rejects():
    broken = ctx()
    object.__setattr__(broken, "warnings", object())  # 잘못된 타입 → 검사 중 예외
    result = evaluate(buy_req(), broken, RISK)
    assert not result.approved
    assert Reject.CHECK_ERROR in result.rejects


def test_all_failures_are_reported():
    result = evaluate(buy_req(), ctx(kill_active=True, warnings=["x"], price=None), RISK)
    assert {Reject.KILL_SWITCH, Reject.BUY_WARNING, Reject.PRICE_MISSING} <= set(result.rejects)
    assert result.to_json()


# ---------------------------------------------------------------- ApprovedOrder


def _approved() -> ApprovedOrder:
    result = evaluate(buy_req(), ctx(), RISK)
    assert result.order is not None
    return result.order


def test_approved_order_cannot_be_constructed_outside_risk():
    with pytest.raises(TypeError):
        ApprovedOrder(symbol="496080", side="BUY", qty=1, limit_price=26_105)  # type: ignore[call-arg]
    with pytest.raises(PermissionError):
        ApprovedOrder(object(), "i", "496080", "BUY", 1, 26_105, 26_109, NOW, 7)  # type: ignore[arg-type]


def test_approved_order_is_immutable_and_not_copyable():
    order = _approved()
    with pytest.raises(AttributeError):
        order.qty = 99  # type: ignore[misc]
    with pytest.raises(TypeError):
        copy.copy(order)
    with pytest.raises(TypeError):
        copy.deepcopy(order)
    with pytest.raises(TypeError):
        pickle.dumps(order)
    with pytest.raises(AttributeError):
        del order.qty
    assert "496080" in repr(order)
    assert not dataclasses.is_dataclass(order)


def test_approved_order_expires_after_60_seconds():
    order = _approved()
    assert order.is_valid(NOW + timedelta(seconds=59))
    assert not order.is_valid(NOW + timedelta(seconds=60))
    order.ensure_valid(NOW + timedelta(seconds=30))
    with pytest.raises(ApprovalExpiredError):
        order.ensure_valid(NOW + timedelta(seconds=61))


def _executor(tmp_path, now):
    from toss_trader.ledger import Ledger
    from toss_trader.paper_broker import PaperBroker

    ledger = Ledger.open(tmp_path / "x.sqlite3")
    ledger.ensure_initial(100_000)
    paper = PaperBroker(now=lambda: now)
    return Executor(ledger, paper, now=lambda: now), paper


async def test_executor_rejects_forged_instance(tmp_path):
    forged = object.__new__(ApprovedOrder)  # __init__을 우회한 위조 객체
    with pytest.raises(PermissionError):
        forged.ensure_valid(NOW)
    ex, _ = _executor(tmp_path, NOW)
    with pytest.raises(PermissionError):
        await ex.submit(forged)


async def test_executor_accepts_only_approved_orders(tmp_path):
    ex, paper = _executor(tmp_path, NOW + timedelta(seconds=1))
    with pytest.raises(TypeError):
        await ex.submit(buy_req())  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        await ex.submit({"symbol": "496080"})  # type: ignore[arg-type]
    iid = ex.create_intent(symbol="496080", side="BUY", qty=2, limit_price=26_105, dossier_id=None)
    order = evaluate(buy_req(intent_id=iid), ctx(), RISK).order
    await ex.submit(order)
    assert len(paper.orders) == 1


async def test_executor_rejects_expired_approval(tmp_path):
    ex, paper = _executor(tmp_path, NOW + timedelta(seconds=61))
    with pytest.raises(ApprovalExpiredError):
        await ex.submit(_approved())
    assert paper.orders == {}


def test_path_check_skips_deviation_and_dossier_but_limits_shape():
    req = buy_req(qty=1, limit_price=18_300, path_check=True)
    assert evaluate(req, ctx(dossier=None), RISK).approved
    assert Reject.PATH_CHECK in evaluate(buy_req(qty=2, limit_price=18_300, path_check=True), ctx(), RISK).rejects
    assert Reject.PATH_CHECK in evaluate(buy_req(qty=1, limit_price=26_000, path_check=True), ctx(), RISK).rejects
    r = evaluate(buy_req(qty=1, limit_price=18_300, path_check=True), ctx(kill_active=True), RISK)
    assert Reject.KILL_SWITCH in r.rejects  # 나머지 검사는 그대로
    assert Reject.PRICE_DEVIATION in evaluate(buy_req(qty=1, limit_price=18_300), ctx(), RISK).rejects


def test_pct_limits_scale_with_peak_equity():
    pct = RiskConfig(max_drawdown_pct=Decimal("10"), daily_realized_loss_limit_pct=Decimal("3"))
    assert pct.drawdown_limit_krw(200_000) == 20_000 and pct.daily_loss_limit_krw(200_000) == 6_000
    assert RISK.drawdown_limit_krw(200_000) == RISK.max_drawdown_krw  # 비율 미설정이면 고정 금액
    big = dict(equity=185_000, peak_equity=200_000, strategy_cash=185_000)
    assert evaluate(buy_req(), ctx(**big), pct).approved  # 낙폭 15,000 < 20,000
    assert not evaluate(buy_req(), ctx(**big), RISK).approved  # 고정 5,000원이면 중지
    r = evaluate(buy_req(), ctx(equity=180_000, peak_equity=200_000), pct)
    assert Reject.DRAWDOWN in r.rejects
    assert Reject.DAILY_LOSS in evaluate(buy_req(), ctx(realized_pnl_today=-3_000), pct).rejects
    assert evaluate(buy_req(), ctx(realized_pnl_today=-2_999), pct).approved


@pytest.mark.parametrize("bad", ["0", "-1", "51"])
def test_pct_limit_range_validated(bad):
    with pytest.raises(ValueError):
        RiskConfig(max_drawdown_pct=Decimal(bad))
    with pytest.raises(ValueError):
        RiskConfig(daily_realized_loss_limit_pct=Decimal(bad))


def test_small_clock_skew_is_tolerated():
    assert evaluate(buy_req(), ctx(system=SystemHealth(clock_skew_sec=2.4)), RISK).approved  # PC 시계 2초대 차이
    strict = RiskConfig(max_clock_skew_sec=Decimal("2"))
    assert Reject.CLOCK_SKEW in evaluate(buy_req(), ctx(system=SystemHealth(clock_skew_sec=2.4)), strict).rejects
