import sys
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_risk import RISK as RISK_CFG, buy_req, ctx, holding_ctx, sell_req  # noqa: E402

from scripts.healthcheck import check_heartbeat  # noqa: E402
from scripts.ip_watch import fetch_public_ip, watch  # noqa: E402
from toss_trader.config import RiskConfig  # noqa: E402
from toss_trader.kill_switch import HealthInputs, KillSwitch, evaluate_auto_halts  # noqa: E402
from toss_trader.ledger import Ledger  # noqa: E402
from toss_trader.notifier import Notifier  # noqa: E402
from toss_trader.notify_agent import deliver_pending  # noqa: E402
from toss_trader.risk import HaltState, Reject, evaluate  # noqa: E402

KST = ZoneInfo("Asia/Seoul")
TODAY = date(2026, 11, 3)


@pytest.fixture
def env(tmp_path):
    ledger = Ledger.open(tmp_path / "db.sqlite3")
    ledger.ensure_initial(100_000)
    return ledger, KillSwitch(ledger, tmp_path / "state" / "KILL")


def test_kill_file_blocks_all_new_orders_in_risk_gate(env):
    ledger, ks = env
    ks.activate("test")
    assert ks.kill_active() and ks.blocks_new_orders(TODAY)
    for req, c in ((buy_req(), ctx(kill_active=ks.kill_active())),
                   (sell_req(qty=3, limit_price=26_095), holding_ctx(kill_active=ks.kill_active()))):
        r = evaluate(req, c, RISK_CFG)
        assert not r.approved and Reject.KILL_SWITCH in r.rejects
    assert ks.halt_state(TODAY) is HaltState.HALT_ALL


def test_escalate_only_upwards_and_resume_requires_confirm(env):
    ledger, ks = env
    assert ks.escalate(HaltState.HALT_BUY, "a", TODAY)
    assert not ks.escalate(HaltState.HALT_BUY_TODAY, "b", TODAY)  # 낮은 단계로 내려가지 않음
    assert ks.halt_state(TODAY) is HaltState.HALT_BUY
    with pytest.raises(PermissionError):
        ks.resume(confirm=False)
    ks.resume(confirm=True)
    assert ks.halt_state(TODAY) is HaltState.NONE


def test_halt_buy_today_expires_next_day(env):
    _, ks = env
    ks.escalate(HaltState.HALT_BUY_TODAY, "daily loss", TODAY)
    assert ks.halt_state(TODAY) is HaltState.HALT_BUY_TODAY
    assert ks.halt_state(TODAY + timedelta(days=1)) is HaltState.NONE


def health(**kw):
    base = dict(realized_pnl_today=0, equity=100_000, peak_equity=100_000, consecutive_api_errors=0,
                price_delayed=False, clock_skew_sec=0.1, reconciliation_ok=True, oldest_unknown_age_sec=None,
                order_attempts_last_minute=0, ip_changed=False, forbidden=False)
    base.update(kw)
    return HealthInputs(**base)


@pytest.mark.parametrize(
    ("kw", "state", "code"),
    [
        (dict(realized_pnl_today=-2_000), HaltState.HALT_BUY_TODAY, "DAILY_LOSS"),
        (dict(equity=95_000), HaltState.HALT_ALL, "MAX_DRAWDOWN"),
        (dict(forbidden=True), HaltState.HALT_ALL, "API_FORBIDDEN"),
        (dict(consecutive_api_errors=3), HaltState.HALT_BUY, "API_ERRORS"),
        (dict(price_delayed=True), HaltState.HALT_BUY, "PRICE_DELAYED"),
        (dict(clock_skew_sec=-5.5), HaltState.HALT_BUY, "CLOCK_SKEW"),
        (dict(reconciliation_ok=False), HaltState.HALT_BUY, "RECONCILIATION_FAILED"),
        (dict(oldest_unknown_age_sec=300), HaltState.HALT_BUY, "UNKNOWN_ORDER"),
        (dict(order_attempts_last_minute=4), HaltState.HALT_BUY, "ORDER_RATE"),
        (dict(ip_changed=True), HaltState.HALT_BUY, "PUBLIC_IP_CHANGED"),
    ],
)
def test_auto_halt_conditions(kw, state, code):
    out = evaluate_auto_halts(health(**kw), RiskConfig())
    assert any(s is state and r.startswith(code) for s, r in out), out


def test_no_auto_halt_when_healthy():
    assert evaluate_auto_halts(health(order_attempts_last_minute=3, oldest_unknown_age_sec=299), RiskConfig()) == []


def test_notifier_dedupes_until_recovered(env):
    ledger, _ = env
    n = Notifier(ledger)
    assert n.error("API_DOWN", "x") is not None
    assert n.error("API_DOWN", "x") is None
    assert n.recovered("API_DOWN") is not None
    assert n.recovered("API_DOWN") is None
    assert n.error("API_DOWN", "again") is not None


def test_notify_agent_delivers_once(env):
    ledger, _ = env
    ledger.add_alert("INFO", "A", "hello")
    shown = []
    assert deliver_pending(ledger, lambda t, b: shown.append((t, b))) == 1
    assert deliver_pending(ledger, lambda t, b: shown.append((t, b))) == 0
    assert shown == [("INFO · A", "hello")]


def test_healthcheck(env):
    ledger, _ = env
    now = datetime(2026, 11, 3, 10, 0, tzinfo=KST)
    assert not check_heartbeat(ledger, now)
    ledger.set_state("heartbeat", (now - timedelta(minutes=1)).isoformat())
    assert check_heartbeat(ledger, now)
    ledger.set_state("heartbeat", (now - timedelta(minutes=4)).isoformat())
    assert not check_heartbeat(ledger, now)
    codes = [r[0] for r in ledger.conn.execute("SELECT code FROM alerts ORDER BY id")]
    assert codes == ["HEARTBEAT_STALE", "HEARTBEAT_STALE_RECOVERED", "HEARTBEAT_STALE"]


def test_ip_change_simulation_halts_buy_and_resume_clears(env):
    ledger, ks = env
    assert watch(ledger, ks, "1.2.3.4", TODAY) == "INITIALIZED"
    assert watch(ledger, ks, "1.2.3.4", TODAY) == "SAME"
    assert watch(ledger, ks, "5.6.7.8", TODAY) == "CHANGED"
    assert ks.halt_state(TODAY) is HaltState.HALT_BUY
    assert ledger.get_state("ip_changed") == "1"
    ks.resume(confirm=True)
    assert ledger.get_state("ip_changed") is None


def test_ip_fetch_failures_alert_after_three(env):
    ledger, ks = env
    for _ in range(2):
        watch(ledger, ks, None, TODAY)
    assert ledger.conn.execute("SELECT COUNT(*) FROM alerts WHERE code='IP_CHECK_FAILED'").fetchone()[0] == 0
    watch(ledger, ks, None, TODAY)
    assert ledger.conn.execute("SELECT COUNT(*) FROM alerts WHERE code='IP_CHECK_FAILED'").fetchone()[0] == 1


def test_fetch_public_ip_falls_back():
    calls = []

    def get(url):
        calls.append(url)
        if len(calls) == 1:
            raise OSError("down")
        return "203.0.113.7\n"

    assert fetch_public_ip(get) == "203.0.113.7"
    assert fetch_public_ip(lambda u: "<html>") is None


def test_auto_halts_use_pct_limits():
    pct = RiskConfig(max_drawdown_pct=Decimal("10"), daily_realized_loss_limit_pct=Decimal("3"))
    assert evaluate_auto_halts(health(equity=185_000, peak_equity=200_000, realized_pnl_today=-5_999), pct) == []
    out = evaluate_auto_halts(health(equity=180_000, peak_equity=200_000, realized_pnl_today=-6_000), pct)
    assert {s for s, _ in out} == {HaltState.HALT_ALL, HaltState.HALT_BUY_TODAY}


def _ks(tmp_path):
    ledger = Ledger.open(tmp_path / "k.sqlite3")
    return ledger, KillSwitch(ledger, tmp_path / "KILL")


def test_transient_halt_buy_recovers_after_10_quiet_minutes(tmp_path):
    ledger, ks = _ks(tmp_path)
    t = datetime(2026, 11, 3, 10, 0, tzinfo=KST)
    ks.escalate(HaltState.HALT_BUY, "API_ERRORS 연속 3회", t.date())
    assert ks.auto_recover([(HaltState.HALT_BUY, "API_ERRORS 연속 3회")], t) is None  # 아직 원인 있음
    assert ks.auto_recover([], t + timedelta(minutes=1)) is None  # 조용해지기 시작
    assert ks.auto_recover([], t + timedelta(minutes=6)) is None
    assert ks.auto_recover([(HaltState.HALT_BUY, "CLOCK_SKEW +3.0s")], t + timedelta(minutes=8)) is None  # 다시 생김
    assert ks.auto_recover([], t + timedelta(minutes=9)) is None
    assert ks.halt_state(t.date()) is HaltState.HALT_BUY
    assert ks.auto_recover([], t + timedelta(minutes=19, seconds=1)) == "API_ERRORS 연속 3회"
    assert ks.halt_state(t.date()) is HaltState.NONE
    assert ledger.conn.execute("SELECT COUNT(*) FROM alerts WHERE code='AUTO_RESUMED'").fetchone()[0] == 1


@pytest.mark.parametrize("reason", ["PUBLIC_IP_CHANGED", "UNKNOWN_ORDER 300s", "ORDER_RATE 4/분"])
def test_non_transient_halt_buy_needs_human(tmp_path, reason):
    _, ks = _ks(tmp_path)
    t = datetime(2026, 11, 3, 10, 0, tzinfo=KST)
    ks.escalate(HaltState.HALT_BUY, reason, t.date())
    ks.auto_recover([], t)
    assert ks.auto_recover([], t + timedelta(hours=2)) is None
    assert ks.halt_state(t.date()) is HaltState.HALT_BUY


def test_halt_all_and_kill_never_auto_recover(tmp_path):
    _, ks = _ks(tmp_path)
    t = datetime(2026, 11, 3, 10, 0, tzinfo=KST)
    ks.escalate(HaltState.HALT_ALL, "API_ERRORS 연속 3회", t.date())
    ks.auto_recover([], t)
    assert ks.auto_recover([], t + timedelta(hours=1)) is None
    _, ks2 = _ks(tmp_path / "b")
    ks2.activate("test")
    assert ks2.auto_recover([], t + timedelta(hours=1)) is None
