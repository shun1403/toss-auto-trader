"""배정금(운용 자금) 늘리기·줄이기.

확인하는 것
- 늘리기는 계좌에 실제로 있는 '운용하지 않는 돈'만 편입한다. 줄이기는 현금만 뺀다(주식을 팔지 않는다).
- 변경 뒤에도 대사가 통과한다.
- 변경액이 손익·낙폭·일일 손실로 잡히지 않는다. 낙폭 한도가 느슨해지지도 않는다(금액 한도·비율 한도 모두).
- 이전 버전이 만든 원장 파일이 그대로 열린다.
"""

import json
import sqlite3
import sys
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_replay import DAY1, KST, World  # noqa: E402

from toss_trader import capital  # noqa: E402
from toss_trader.config import Mode, RiskConfig  # noqa: E402
from toss_trader.dashboard.data import snapshot  # noqa: E402
from toss_trader.dashboard.server import DashboardActions  # noqa: E402
from toss_trader.kill_switch import HealthInputs, evaluate_auto_halts  # noqa: E402
from toss_trader.ledger import _MIGRATION_1, _MIGRATION_2, Ledger, LedgerError  # noqa: E402
from toss_trader.main import TraderApp, restore_paper_state  # noqa: E402
from toss_trader.market_data import Quote  # noqa: E402
from toss_trader.paper_broker import PaperBroker  # noqa: E402
from toss_trader.reconciliation import PaperAccount  # noqa: E402
from toss_trader.risk import HaltState  # noqa: E402

T = "2026-11-03T10:00:00+09:00"
SYM = "496080"


@pytest.fixture
def ledger(tmp_path):
    lg = Ledger.open(tmp_path / "trader.sqlite3")
    lg.ensure_initial(100_000)
    yield lg
    lg.close()


# ---------------------------------------------------------------- 원장


def test_increase_needs_money_that_is_really_in_the_account(ledger):
    with pytest.raises(LedgerError, match="0원뿐"):
        ledger.add_capital(50_000, "숫자만 올리기")  # 격리된 입금이 없으면 거부
    assert ledger.capital_base() == 100_000 and ledger.strategy_cash() == 100_000

    qid = ledger.quarantine_deposit(50_000, "외부 입금")
    with pytest.raises(LedgerError):
        ledger.add_capital(50_001, "입금보다 많이")
    cid = ledger.add_capital(30_000, "일부 편입", at=T)
    assert ledger.capital_base() == 130_000 and ledger.strategy_cash() == 130_000
    assert ledger.excluded_external_cash_krw() == 20_000
    assert ledger.unclassified_quarantine() == [(qid, 50_000)]  # 남은 돈이 있으니 아직 분류 대기
    [c] = ledger.capital_changes()
    assert (c.id, c.type, c.amount_krw, c.note, c.created_at) == (cid, "CAPITAL_IN", 30_000, "일부 편입", T)

    ledger.add_capital(20_000, "나머지 편입")
    assert ledger.excluded_external_cash_krw() == 0 and ledger.capital_base() == 150_000
    assert ledger.unclassified_quarantine() == []  # 남은 돈이 없으면 물을 것이 없어 자동 정리
    ledger.check_invariant()


def test_decrease_only_takes_cash_and_can_be_put_back(ledger):
    ledger.record_fill("o1", SYM, "BUY", 3, 78_000, 12, 0, T)
    assert ledger.strategy_cash() == 21_988
    with pytest.raises(LedgerError, match="21,988원뿐"):
        ledger.remove_capital(30_000, "현금보다 많이")  # 주식에 들어간 돈은 뺄 수 없다
    with pytest.raises(LedgerError, match="1,988원뿐"):
        ledger.remove_capital(10_000, "미체결 매수 예약분", reserved_krw=20_000)
    ledger.remove_capital(10_000, "줄이기")
    assert ledger.capital_base() == 90_000 and ledger.strategy_cash() == 11_988
    assert ledger.excluded_external_cash_krw() == 10_000  # 계좌에는 그대로 있고 전략만 쓰지 않는다
    assert ledger.buy_budget(broker_cash_buying_power=21_988, cash_reserve_krw=0) == 11_988
    assert ledger.position(SYM).qty == 3  # 주식은 그대로
    ledger.check_invariant()

    ledger.add_capital(10_000, "되돌리기")
    assert ledger.capital_base() == 100_000 and ledger.excluded_external_cash_krw() == 0
    ledger.check_invariant()


@pytest.mark.parametrize("amount", [0, -1, True, 1.5, "1000", None])
def test_bad_amounts_rejected(ledger, amount):
    ledger.quarantine_deposit(10_000, "x")
    for fn in (ledger.add_capital, ledger.remove_capital, ledger.record_external_out):
        with pytest.raises((LedgerError, TypeError)):
            fn(amount, "x")
    with pytest.raises(LedgerError):
        ledger.add_capital(1_000, "  ")  # 사유 없음
    assert ledger.capital_changes() == []


def test_capital_changes_are_append_only(ledger):
    ledger.quarantine_deposit(5_000, "x")
    ledger.add_capital(5_000, "편입")
    with pytest.raises(sqlite3.DatabaseError):
        ledger.conn.execute("UPDATE capital_changes SET amount_krw = 1")
    with pytest.raises(sqlite3.DatabaseError):
        ledger.conn.execute("DELETE FROM capital_changes")
    with pytest.raises(sqlite3.IntegrityError):
        ledger.conn.execute("INSERT INTO capital_changes(type, amount_krw, note) VALUES ('BONUS', 1, 'x')")


def test_dividend_cannot_reuse_money_already_moved(ledger):
    qid = ledger.quarantine_deposit(30_000, "입금")
    ledger.add_capital(20_000, "편입")
    with pytest.raises(LedgerError, match="이미 운용 자금으로"):
        ledger.classify(qid, "dividend")  # 30,000 중 20,000은 이미 원금으로 들어갔다
    assert ledger.strategy_cash() == 120_000
    ledger.classify(qid, "ignore")
    assert ledger.excluded_external_cash_krw() == 10_000
    ledger.check_invariant()


def test_external_out_is_limited_to_outside_money(ledger):
    qid = ledger.quarantine_deposit(30_000, "실수 입금")
    with pytest.raises(LedgerError):
        ledger.record_external_out(30_001, "넘침")
    ledger.record_external_out(30_000, "빼 감")
    assert ledger.excluded_external_cash_krw() == 0 and ledger.strategy_cash() == 100_000
    assert ledger.capital_base() == 100_000 and ledger.unclassified_quarantine() == []
    assert qid and ledger.capital_changes()[0].type == "EXTERNAL_OUT"
    ledger.check_invariant()


def _old_ledger_file(path: Path) -> None:
    """이전 버전(스키마 2)이 만든 원장 파일을 그대로 만든다: 체결·격리 입금·분배금·자산 기록 포함."""
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT 'x')")
    for v, sql in ((1, _MIGRATION_1), (2, _MIGRATION_2)):
        conn.executescript(f"BEGIN;\n{sql}\nINSERT INTO schema_migrations(version) VALUES ({v});\nCOMMIT;")
    conn.execute("INSERT INTO capital_events(type, amount_krw, note) VALUES ('INITIAL', 100000, '최초 배정금')")
    conn.execute("INSERT INTO capital_events(type, amount_krw, note) VALUES ('QUARANTINED_DEPOSIT', 1500, '분배금?')")
    conn.execute("INSERT INTO capital_classifications(event_id, classification) VALUES (2, 'dividend')")
    conn.execute("INSERT INTO capital_events(type, amount_krw, ref_id, note) VALUES ('DIVIDEND', 1500, 2, 'x')")
    conn.execute("INSERT INTO capital_events(type, amount_krw, note) VALUES ('QUARANTINED_DEPOSIT', 30000, '실수')")
    conn.execute("INSERT INTO capital_classifications(event_id, classification) VALUES (4, 'ignore')")
    conn.execute(
        "INSERT INTO fills(order_id, symbol, side, filled_qty_cum, filled_amount, commission, tax, qty_delta, "
        "amount_delta, commission_delta, tax_delta, realized_pnl_delta, filled_at) "
        f"VALUES ('o1','{SYM}','BUY',2,52000,8,0,2,52000,8,0,0,'{T}')")
    conn.execute(f"INSERT INTO positions(symbol, qty, cost_basis_krw) VALUES ('{SYM}', 2, 52000)")
    for d, eq, peak in (("2026-11-02", 100_000, 100_000), ("2026-11-03", 103_492, 103_492), ("2026-11-04", 101_492, 103_492)):
        conn.execute("INSERT INTO daily_risk(date, peak_equity, equity) VALUES (?,?,?)", (d, peak, eq))
    conn.execute("INSERT INTO control_state(key, value) VALUES ('mode', 'paper')")
    conn.close()


def test_old_ledger_file_opens_unchanged(tmp_path):
    path = tmp_path / "old.sqlite3"
    _old_ledger_file(path)
    lg = Ledger.open(path)
    lg.ensure_initial(100_000)
    assert lg.schema_version() == 3
    # 예전 값이 그대로다
    assert lg.initial_capital() == 100_000 and lg.capital_base() == 100_000
    assert lg.strategy_cash() == 100_000 - 52_000 - 8 + 1_500
    assert lg.excluded_external_cash_krw() == 30_000 and lg.unclassified_quarantine() == []
    assert lg.position(SYM).qty == 2 and lg.get_state("mode") == "paper"
    assert lg.recorded_peak_equity() == 103_492  # 가장 최근 기록 = 이전 버전의 MAX(peak_equity)
    assert lg.conn.execute("SELECT COUNT(*), COUNT(capital_base) FROM daily_risk").fetchone() == (3, 0)
    assert lg.capital_changes() == []
    lg.check_invariant()
    # 열고 나서 새 기능도 쓸 수 있다: 전에 '제외'해 둔 30,000원을 편입
    lg.add_capital(30_000, "편입")
    assert lg.capital_base() == 130_000 and lg.excluded_external_cash_krw() == 0
    lg.check_invariant()
    lg.close()
    # 다시 열어도(이전이 끝난 파일) 그대로다
    again = Ledger.open(path)
    assert again.schema_version() == 3 and again.capital_base() == 130_000
    again.close()


def test_old_ledger_file_feeds_dashboard(tmp_path):
    from toss_trader.config import AppConfig, Config, PathsConfig

    config = Config(app=AppConfig(mode="paper", paths=PathsConfig(base_dir=tmp_path)))
    config.app.paths.db_path.parent.mkdir(parents=True, exist_ok=True)
    _old_ledger_file(config.app.paths.db_path)
    lg = Ledger.open(config.app.paths.db_path)
    s = snapshot(config, lg, datetime(2026, 11, 4, 16, 0, tzinfo=KST), tmp_path / "config")
    assert s["money"]["principal"] == 100_000 and s["money"]["pnl"] == 1_492
    assert s["money"]["peak"] == 103_492 and s["money"]["drawdown"] == 2_000
    assert [p["principal"] for p in s["equity_series"]] == [100_000] * 3
    lg.close()


@pytest.mark.parametrize(("peak", "equity", "delta"), [
    (101_992, 98_992, 50_000), (101_992, 98_992, -40_000), (100_000, 100_000, 25_000), (300_000, 210_000, -200_000),
])
def test_rebase_peak_keeps_drawdown(peak, equity, delta):
    fixed = capital.rebase_peak(peak, equity, delta, proportional=False)
    assert fixed - (equity + delta) == peak - equity  # 금액 한도: 낙폭 금액이 그대로
    scaled = capital.rebase_peak(peak, equity, delta, proportional=True)
    before, after = (peak - equity) / peak, (scaled - (equity + delta)) / scaled
    assert after == pytest.approx(before, abs=1e-4)  # 비율 한도: 낙폭 비율이 그대로
    assert after >= before - 1e-9  # 올림 → 한도 쪽으로 보수적(희석되지 않는다)


moves = st.lists(st.tuples(st.sampled_from(["deposit", "in", "out", "leave", "buy", "sell", "dividend"]),
                           st.integers(1, 60_000)), max_size=25)


@settings(max_examples=80, deadline=None)
@given(moves=moves)
def test_invariant_holds_under_any_sequence(tmp_path_factory, moves):
    lg = Ledger.open(tmp_path_factory.mktemp("cap") / "p.sqlite3")
    lg.ensure_initial(100_000)
    held, n = 0, 0
    for kind, amt in moves:
        n += 1
        try:
            if kind == "deposit":
                lg.quarantine_deposit(amt, "x")
            elif kind == "in":
                lg.add_capital(amt, "in")
            elif kind == "out":
                lg.remove_capital(amt, "out")
            elif kind == "leave":
                lg.record_external_out(amt, "leave")
            elif kind == "dividend":
                q = lg.unclassified_quarantine()
                if q:
                    lg.classify(q[0][0], "dividend")
            elif kind == "buy" and lg.strategy_cash() >= 10_000 + 5:
                lg.record_fill(f"b{n}", SYM, "BUY", 1, 10_000, 5, 0, T)
                held += 1
            elif kind == "sell" and held:
                lg.record_fill(f"s{n}", SYM, "SELL", 1, 9_000 + amt % 2_000, 5, 0, T)
                held -= 1
        except LedgerError:
            pass  # 거부된 변경은 아무것도 남기지 않아야 한다
        lg.check_invariant()
        assert lg.strategy_cash() >= 0 and lg.excluded_external_cash_krw() >= 0
    lg.close()


# ---------------------------------------------------------------- 트레이더 (요청 → 대사 → 적용)


def hold_two(w, *, peak_price=27_000, price=25_500):
    """2주 보유, 최고점에서 조금 내려온 상태(낙폭 3,000원, 손익 −1,008원)를 만든다."""
    w.ledger.record_fill("o1", SYM, "BUY", 2, 52_000, 8, 0, T)
    w.paper.holdings = {SYM: 2}
    w.paper.cash = w.ledger.strategy_cash()
    w.app._update_equity(peak_price, DAY1)
    w.gw.price = price
    return w.app._update_equity(price, DAY1)


async def change(w, kind, amount, rid="r1", at=None):
    w.ledger.set_state(capital.REQUEST_KEY, capital.CapitalRequest(rid, kind, amount, at or w.clock()).to_json())
    await w.app.tick()
    await w.drain()
    res = json.loads(w.ledger.get_state(capital.RESULT_KEY))
    assert res["id"] == rid and w.ledger.get_state(capital.REQUEST_KEY) is None
    return res


async def health(w):
    equity, peak = w.app._update_equity(w.gw.price, w.clock().date())
    return HealthInputs(realized_pnl_today=w.ledger.realized_pnl_net_on(w.clock().date()), equity=equity,
                        peak_equity=peak, consecutive_api_errors=0, price_delayed=False, clock_skew_sec=0.1,
                        reconciliation_ok=w.app.last_recon_ok, oldest_unknown_age_sec=None,
                        order_attempts_last_minute=0, ip_changed=False, forbidden=False)


async def recon_ok(w, trigger="check"):
    ok = await w.app.reconcile(trigger)
    row = w.ledger.conn.execute("SELECT ok, diffs_json FROM reconciliation_runs ORDER BY id DESC LIMIT 1").fetchone()
    return ok, row


@pytest.fixture
async def paper(tmp_path):
    w = World(tmp_path)  # 페이퍼 모드, 금액 한도(낙폭 5,000원)
    w.app.paper_deposit = w.paper.deposit
    await w.app.startup()
    return w


@pytest.fixture
async def live(tmp_path):
    """실거래 모드와 같은 조건: 계좌(여기서는 가짜 브로커)의 현금이 실제 돈이고, 가상 입금이 없다."""
    w = World(tmp_path, mode=Mode.APPROVE, live_trading=True)
    await w.app.startup()
    return w


async def test_paper_increase_is_not_profit_or_drawdown(paper):
    w = paper
    equity, peak = hold_two(w)
    assert (equity, peak) == (98_992, 101_992)
    before = snapshot(w.config, w.ledger, w.clock(), w.tmp / "config")["money"]
    assert (before["pnl"], before["drawdown"], before["principal"]) == (-1_008, 3_000, 100_000)

    res = await change(w, "in", 50_000)
    assert res["ok"], res
    assert w.ledger.capital_base() == 150_000 and w.ledger.strategy_cash() == 97_992
    assert w.paper.cash == 97_992  # 가상 계좌에도 같은 돈이 들어갔다
    assert (await recon_ok(w))[0]  # 변경 뒤 대사 통과

    after = snapshot(w.config, w.ledger, w.clock(), w.tmp / "config")["money"]
    assert after["equity"] == before["equity"] + 50_000
    assert (after["pnl"], after["drawdown"]) == (before["pnl"], before["drawdown"])  # 손익·낙폭 그대로
    assert after["peak"] == before["peak"] + 50_000 and after["realized_today"] == before["realized_today"]
    assert evaluate_auto_halts(await health(w), w.config.risk) == []
    assert w.app.kill.halt_state(DAY1) is HaltState.NONE
    assert w.intents() == []  # 주문은 만들지 않는다
    notes = [c.note for c in w.ledger.capital_changes()]
    assert notes == ["대시보드 운용 자금 늘리기 (페이퍼 가상 입금)"]
    assert w.ledger.conn.execute(
        "SELECT note FROM capital_events WHERE type='QUARANTINED_DEPOSIT'").fetchone()[0].startswith("페이퍼 가상 입금")


async def test_increase_does_not_loosen_drawdown_limit(paper):
    """돈을 넣어도 최고점이 같이 올라가므로, 넣기 전부터의 낙폭이 지워지지 않는다."""
    w = paper
    hold_two(w)  # 낙폭 3,000원 (한도 5,000원)
    assert (await change(w, "in", 50_000))["ok"]
    w.gw.price = 24_400  # 2주 × 1,100원 = 2,200원 더 하락 → 최고점 대비 5,200원
    h = await health(w)
    assert h.peak_equity - h.equity == 5_200
    assert (HaltState.HALT_ALL, "MAX_DRAWDOWN 5,200원") in evaluate_auto_halts(h, w.config.risk)


async def test_decrease_is_not_loss_or_drawdown_and_never_sells(paper):
    w = paper
    hold_two(w)
    before = snapshot(w.config, w.ledger, w.clock(), w.tmp / "config")["money"]

    res = await change(w, "out", 60_000, "big")  # 현금은 47,992원뿐
    assert not res["ok"] and "47,992원뿐" in res["message"] and "자동으로 팔지 않습니다" in res["message"]
    assert w.ledger.capital_base() == 100_000 and w.ledger.position(SYM).qty == 2 and w.intents() == []
    assert w.alerts("CAPITAL_REJECTED") == 1

    res = await change(w, "out", 40_000, "ok")
    assert res["ok"], res
    assert w.ledger.capital_base() == 60_000 and w.ledger.strategy_cash() == 7_992
    assert w.ledger.excluded_external_cash_krw() == 40_000
    assert w.paper.cash == 47_992  # 돈은 계좌에 그대로 있다
    assert (await recon_ok(w))[0]
    assert await w.app._buy_budget() == 0  # 예비금 20,000원 아래 → 뺀 돈으로는 사지 않는다

    after = snapshot(w.config, w.ledger, w.clock(), w.tmp / "config")["money"]
    assert after["equity"] == before["equity"] - 40_000
    assert (after["pnl"], after["drawdown"]) == (before["pnl"], before["drawdown"])
    assert after["realized_today"] == before["realized_today"] == -8  # 매수 수수료뿐. 줄인 40,000원은 손실이 아니다
    assert evaluate_auto_halts(await health(w), w.config.risk) == []  # 40,000원이 낙폭으로 잡히면 전체 중지였다
    assert w.app.kill.halt_state(DAY1) is HaltState.NONE
    assert w.ledger.position(SYM).qty == 2 and w.intents() == []
    assert w.alerts("CAPITAL_CHANGED") == 1


async def test_decrease_respects_open_buy_reservation_and_floor(paper):
    w = paper
    iid = w.app.executor.create_intent(symbol=SYM, side="BUY", qty=2, limit_price=26_000, dossier_id=None)
    from test_risk import RISK, DossierRef, buy_req, ctx
    from toss_trader.risk import evaluate

    now = w.clock()
    order = evaluate(buy_req(qty=2, limit_price=26_000, intent_id=iid),
                     ctx(now=now, price_at=now, dossier=DossierRef(7, SYM, "BUY", now)), RISK).order
    await w.app.executor.submit(order)  # 미체결 매수 52,000원 + 수수료
    w.clock.t += timedelta(minutes=2)
    res = await change(w, "out", 60_000, "a")
    assert not res["ok"] and "미체결 매수 예약" in res["message"]
    await w.app.executor.cancel_open("BUY")
    await w.drain()
    w.clock.t += timedelta(minutes=2)
    res = await change(w, "out", 99_500, "b")  # 500원만 남기려 함
    assert not res["ok"] and "0원으로 만들 수는 없습니다" in res["message"]
    assert (await change(w, "out", 99_000, "c"))["ok"]
    assert w.ledger.strategy_cash() == 1_000 and (await recon_ok(w))[0]


async def test_paper_restart_keeps_outside_money_in_account(paper):
    w = paper
    hold_two(w)
    assert (await change(w, "out", 40_000))["ok"]
    paper2 = PaperBroker(now=w.clock)  # 서비스 재시작: 가상 계좌가 새로 만들어진다
    app2 = TraderApp(w.config, w.ledger, w.gw, paper2, PaperAccount(paper2), mode=lambda: Mode.PAPER, now=w.clock,
                     config_dir=w.tmp / "config")
    restore_paper_state(paper2, app2.executor)
    assert paper2.cash == 47_992 and paper2.holdings == {SYM: 2}
    await app2.startup()
    assert w.ledger.conn.execute("SELECT ok FROM reconciliation_runs ORDER BY id DESC LIMIT 1").fetchone()[0] == 1
    assert app2.kill.halt_state(DAY1) is HaltState.NONE


async def test_live_increase_needs_a_real_deposit(live):
    w = live
    res = await change(w, "in", 50_000, "no-deposit")
    assert not res["ok"] and "운용하지 않는 돈이 0원뿐" in res["message"] and "입금" in res["message"]
    assert w.ledger.capital_base() == 100_000 and w.ledger.capital_changes() == []

    w.paper.cash += 50_000  # 사용자가 계좌에 50,000원을 입금했다
    res = await change(w, "in", 70_000, "too-much")
    assert not res["ok"] and "50,000원뿐" in res["message"]  # 요청할 때 대사가 입금을 격리로 잡았다
    assert w.ledger.unclassified_quarantine() != [] and w.ledger.strategy_cash() == 100_000

    res = await change(w, "in", 50_000, "ok")
    assert res["ok"], res
    assert w.ledger.capital_base() == 150_000 and w.ledger.strategy_cash() == 150_000
    assert w.ledger.excluded_external_cash_krw() == 0 and w.ledger.unclassified_quarantine() == []
    ok, row = await recon_ok(w)
    assert ok and json.loads(row[1])["diffs"] == []
    money = snapshot(w.config, w.ledger, w.clock(), w.tmp / "config")["money"]
    assert (money["principal"], money["pnl"], money["drawdown"]) == (150_000, 0, 0)
    assert w.app.kill.halt_state(DAY1) is HaltState.NONE and w.intents() == []


async def test_live_never_exceeds_real_account_cash(live):
    """원장에는 운용하지 않는 돈이 있다고 적혀 있어도 계좌에 그 돈이 없으면 편입하지 않는다."""
    w = live
    w.ledger.quarantine_deposit(50_000, "원장에만 있는 돈")  # 계좌 현금은 그대로 100,000원
    res = await change(w, "in", 50_000)
    assert not res["ok"]
    assert w.ledger.capital_base() == 100_000 and w.ledger.strategy_cash() == 100_000


async def test_reconciliation_accepts_outside_money_leaving_but_not_strategy_money(live):
    w = live
    assert (await change(w, "out", 30_000))["ok"]
    assert w.ledger.excluded_external_cash_krw() == 30_000

    w.paper.cash -= 20_000  # 운용하지 않는 돈 중 20,000원을 사용자가 계좌 밖으로 빼 감
    ok, row = await recon_ok(w, "after-20k")
    assert ok and any(a.startswith("EXTERNAL_OUT#") for a in json.loads(row[1])["actions"])
    assert w.ledger.excluded_external_cash_krw() == 10_000 and w.ledger.strategy_cash() == 70_000
    assert w.ledger.capital_base() == 70_000  # 운용 원금은 그대로
    assert w.app.kill.halt_state(DAY1) is HaltState.NONE and w.alerts("OUTSIDE_CASH_LEFT") == 1
    assert (await recon_ok(w, "again"))[0]  # 다음 대사는 차이 없음

    w.paper.cash -= 10_001  # 남은 10,000원보다 1원 더 → 전략 돈이 빈 것
    ok, row = await recon_ok(w, "too-much")
    assert not ok and "HALT_ALL" in json.loads(row[1])["actions"]
    assert w.app.kill.halt_state(DAY1) is HaltState.HALT_ALL
    assert w.ledger.excluded_external_cash_krw() == 10_000  # 넘친 경우에는 아무것도 기록하지 않는다


async def test_shortfall_without_outside_money_still_halts(live):
    w = live
    w.paper.cash -= 500
    assert not (await recon_ok(w))[0]
    assert w.app.kill.halt_state(DAY1) is HaltState.HALT_ALL


async def test_change_refused_when_reconciliation_fails(live):
    w = live
    w.paper.holdings = {SYM: 1}  # 원장에 없는 보유(수동 매매)
    res = await change(w, "out", 10_000)
    assert not res["ok"] and "대사 불일치" in res["message"]
    assert w.ledger.capital_changes() == []


async def test_stale_or_mismatched_requests_are_dropped(paper):
    w = paper
    res = await change(w, "in", 10_000, "old", at=w.clock() - timedelta(seconds=capital.REQUEST_MAX_AGE_SEC + 1))
    assert not res["ok"] and "오래돼" in res["message"]
    w.ledger.set_state(capital.REQUEST_KEY, "{broken")
    await w.app.tick()
    assert json.loads(w.ledger.get_state(capital.RESULT_KEY))["ok"] is False
    w.mode = Mode.APPROVE  # 모드는 바꿨지만 재시작 전(주문 경로는 아직 페이퍼)
    res = await change(w, "in", 10_000, "mismatch")
    assert not res["ok"] and "재시작" in res["message"]
    assert w.ledger.capital_changes() == [] and w.paper.cash == 100_000


async def test_percent_limits_keep_drawdown_ratio(tmp_path):
    w = World(tmp_path)
    w.app.paper_deposit = w.paper.deposit
    pct = RiskConfig(max_drawdown_pct=Decimal("25"), daily_realized_loss_limit_pct=Decimal("5"))
    w.app.cfg = w.config.model_copy(update={"risk": pct})
    await w.app.startup()
    equity, peak = hold_two(w, peak_price=30_000, price=23_000)  # 107,992 → 93,992: 낙폭 12.96%
    ratio = (peak - equity) / peak

    assert (await change(w, "in", 100_000, "in"))["ok"]
    h = await health(w)
    assert h.equity == equity + 100_000
    assert (h.peak_equity - h.equity) / h.peak_equity == pytest.approx(ratio, abs=1e-4)  # 돈을 넣어도 희석되지 않는다
    assert evaluate_auto_halts(h, pct) == []

    w.clock.t += timedelta(minutes=2)
    assert (await change(w, "out", 120_000, "out"))["ok"]
    h = await health(w)
    assert h.equity == equity - 20_000
    assert (h.peak_equity - h.equity) / h.peak_equity == pytest.approx(ratio, abs=1e-4)  # 빼도 가짜 낙폭이 없다
    assert evaluate_auto_halts(h, pct) == []
    assert (await recon_ok(w))[0]


async def test_change_while_price_is_stale_keeps_pnl(paper):
    """장이 닫혀 시세가 오래됐을 때 바꿔도 화면의 손익이 뛰지 않는다(마지막 평가에 변경액만 더한다)."""
    w = paper
    hold_two(w)

    async def stale_quote(symbol):
        return Quote(symbol, w.gw.price, w.clock() - timedelta(hours=3), "rest", True)

    w.gw.quote = stale_quote
    w.clock.at(19, 0)
    assert (await change(w, "in", 20_000))["ok"]
    money = snapshot(w.config, w.ledger, w.clock(), w.tmp / "config")["money"]
    assert (money["equity"], money["principal"], money["pnl"], money["drawdown"]) == (118_992, 120_000, -1_008, 3_000)


async def test_next_day_series_shows_principal_step(paper):
    w = paper
    hold_two(w)
    w.clock.at(10, 0, day=DAY1 + timedelta(days=1))
    assert (await change(w, "in", 50_000))["ok"]
    s = snapshot(w.config, w.ledger, w.clock(), w.tmp / "config")
    assert [(p["date"], p["principal"], p["pnl"]) for p in s["equity_series"]] == [
        ("2026-11-03", 100_000, -1_008), ("2026-11-04", 150_000, -1_008)]
    assert s["capital"]["history"][0]["type"] == "CAPITAL_IN" and s["capital"]["principal"] == 150_000


# ---------------------------------------------------------------- 대시보드 → 트레이더


async def test_dashboard_only_leaves_a_request(paper):
    w = paper
    actions = DashboardActions(w.config, lambda: Ledger.open(w.config.app.paths.db_path), now=w.clock)
    for body in ({"kind": "in", "amount": 500}, {"kind": "in", "amount": "50000"}, {"kind": "up", "amount": 50_000},
                 {"kind": "out", "amount": True}, {"kind": "in", "amount": capital.MAX_CHANGE_KRW + 1}):
        ok, msg, rid = actions.request_capital(body)
        assert not ok and rid is None, body
    assert w.ledger.get_state(capital.REQUEST_KEY) is None

    ok, msg, rid = actions.request_capital({"kind": "in", "amount": 50_000})
    assert not ok and "트레이더가 실행 중일 때만" in msg  # 하트비트 없음

    await w.app.tick()  # 트레이더가 돌고 있다
    ok, msg, rid = actions.request_capital({"kind": "in", "amount": 50_000})
    assert ok and rid
    assert w.ledger.capital_base() == 100_000  # 대시보드는 원장을 고치지 않는다
    snap = snapshot(w.config, w.ledger, w.clock(), w.tmp / "config")
    assert snap["capital"]["pending"] is True and snap["capital"]["virtual"] is True
    assert actions.run("capital", {"kind": "out", "amount": 10_000}) == (False, "앞선 변경 요청을 처리하는 중입니다. 잠시 뒤 다시 요청하세요.")

    await w.app.tick()  # 트레이더가 대사 뒤 적용
    snap = snapshot(w.config, w.ledger, w.clock(), w.tmp / "config")
    cap = snap["capital"]
    assert cap["pending"] is False and cap["result"]["id"] == rid and cap["result"]["ok"] is True
    assert (cap["principal"], cap["outside_cash"], snap["money"]["pnl"]) == (150_000, 0, 0)
    assert "운용 원금 100,000 → 150,000원" in cap["result"]["message"]


async def test_dashboard_refuses_when_trader_heartbeat_is_old(paper):
    w = paper
    await w.app.tick()
    w.clock.t += timedelta(seconds=61)
    actions = DashboardActions(w.config, lambda: Ledger.open(w.config.app.paths.db_path), now=w.clock)
    ok, msg, _ = actions.request_capital({"kind": "out", "amount": 10_000})
    assert not ok and "트레이더가 실행 중일 때만" in msg


# ---------------------------------------------------------------- 이벤트 일정 만료 알림 (트레이더)


async def test_trader_warns_once_a_day_when_events_file_is_expiring(tmp_path):
    w = World(tmp_path)
    await w.app.startup()
    await w.app.tick()
    assert w.alerts("EVENTS_FILE_EXPIRING") == 0 and w.alerts("EVENTS_FILE_EXPIRED") == 0  # 10/25 갱신 → 36일 남음

    events = tmp_path / "config" / "events.toml"
    events.write_text("updated = 2026-09-30\n", encoding="utf-8")  # 11/14까지 → 11일 남음
    w.clock.t += timedelta(minutes=2)
    await w.app.tick()
    w.clock.t += timedelta(minutes=2)
    await w.app.tick()
    assert w.alerts("EVENTS_FILE_EXPIRING") == 1  # 하루 한 번만
    msg = w.ledger.conn.execute("SELECT message FROM alerts WHERE code='EVENTS_FILE_EXPIRING'").fetchone()[0]
    assert "11일 뒤(2026-11-14) 만료" in msg

    events.write_text("updated = 2026-09-01\n", encoding="utf-8")  # 만료
    w.clock.at(9, 0, day=DAY1 + timedelta(days=1))
    await w.app.tick()
    assert w.alerts("EVENTS_FILE_EXPIRED") == 1
    assert w.app._events(w.clock().date()).blocked is None  # 매수 판단에서는 V2 실패(매수 막힘)
