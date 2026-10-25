import sqlite3
import subprocess
import sys
import textwrap
from datetime import date
from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from toss_trader.ledger import Ledger, LedgerError

T = "2026-11-03T10:00:00+09:00"


@pytest.fixture
def ledger(tmp_path):
    lg = Ledger.open(tmp_path / "trader.sqlite3")
    lg.ensure_initial(100_000)
    yield lg
    lg.close()


def test_schema_version_recorded(ledger):
    assert ledger.schema_version() >= 1
    assert ledger.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_initial_is_single_and_immutable(ledger):
    ledger.ensure_initial(100_000)  # 같은 값이면 무시
    assert ledger.conn.execute("SELECT COUNT(*) FROM capital_events WHERE type='INITIAL'").fetchone()[0] == 1
    with pytest.raises(LedgerError):
        ledger.ensure_initial(200_000)
    with pytest.raises(sqlite3.DatabaseError):
        ledger.conn.execute("UPDATE capital_events SET amount_krw = 1 WHERE type='INITIAL'")
    with pytest.raises(sqlite3.DatabaseError):
        ledger.conn.execute("DELETE FROM capital_events")
    with pytest.raises(sqlite3.IntegrityError):
        ledger.conn.execute("INSERT INTO capital_events(type, amount_krw) VALUES ('INITIAL', 100000)")
    assert ledger.strategy_cash() == 100_000


def test_fills_are_append_only(ledger):
    ledger.record_fill("o1", "496080", "BUY", 1, 26_100, 4, 0, T)
    with pytest.raises(sqlite3.DatabaseError):
        ledger.conn.execute("UPDATE fills SET commission = 0")
    with pytest.raises(sqlite3.DatabaseError):
        ledger.conn.execute("DELETE FROM fills")


def test_partial_fills_multiple_prices_then_full_exit(ledger):
    # 매수 주문 o1: 3회 부분 체결 (누적 값으로 들어온다)
    assert ledger.record_fill("o1", "496080", "BUY", 1, 26_100, 4, 0, T)
    assert ledger.record_fill("o1", "496080", "BUY", 2, 52_205, 8, 0, T)  # 2번째 26,105
    assert ledger.record_fill("o1", "496080", "BUY", 3, 78_315, 12, 0, T)  # 3번째 26,110
    pos = ledger.position("496080")
    assert pos.qty == 3
    assert pos.cost_basis_krw == 78_315
    assert ledger.strategy_cash() == 100_000 - 78_315 - 12

    # 매도 주문 o2: 2회 부분 체결 후 전량
    ledger.record_fill("o2", "496080", "SELL", 1, 26_300, 4, 0, T)
    pos = ledger.position("496080")
    assert pos.qty == 2
    assert pos.cost_basis_krw == 78_315 - 78_315 // 3
    ledger.record_fill("o2", "496080", "SELL", 3, 79_000, 12, 0, T)
    pos = ledger.position("496080")
    assert pos.qty == 0
    assert pos.cost_basis_krw == 0
    assert pos.realized_pnl_krw == 79_000 - 78_315
    assert ledger.total_costs_krw() == 24
    assert ledger.strategy_cash() == 100_000 + (79_000 - 78_315) - 24
    ledger.check_invariant()


def test_tax_is_a_cost(ledger):
    ledger.record_fill("o1", "496080", "BUY", 1, 26_100, 4, 0, T)
    ledger.record_fill("o2", "496080", "SELL", 1, 26_200, 4, 7, T)
    assert ledger.strategy_cash() == 100_000 - 26_100 - 4 + 26_200 - 4 - 7
    assert ledger.realized_pnl_net_on(date(2026, 11, 3)) == 100 - 15


def test_duplicate_fill_event_is_ignored(ledger):
    assert ledger.record_fill("o1", "496080", "BUY", 2, 52_200, 8, 0, T)
    assert ledger.record_fill("o1", "496080", "BUY", 2, 52_200, 8, 0, T) is None
    assert ledger.record_fill("o1", "496080", "BUY", 1, 26_100, 4, 0, T) is None  # 역순(과거 누적값)
    assert ledger.position("496080").qty == 2
    assert ledger.strategy_cash() == 100_000 - 52_208


def test_cannot_sell_more_than_held(ledger):
    ledger.record_fill("o1", "496080", "BUY", 1, 26_100, 4, 0, T)
    with pytest.raises(LedgerError):
        ledger.record_fill("o2", "496080", "SELL", 2, 52_000, 8, 0, T)
    assert ledger.position("496080").qty == 1


def test_cumulative_values_must_not_decrease(ledger):
    ledger.record_fill("o1", "496080", "BUY", 2, 52_200, 8, 0, T)
    with pytest.raises(LedgerError):
        ledger.record_fill("o1", "496080", "BUY", 3, 50_000, 8, 0, T)


def test_quarantined_deposit_does_not_increase_budget(ledger):
    before = ledger.buy_budget(broker_cash_buying_power=100_000, cash_reserve_krw=20_000)
    assert before == 80_000
    qid = ledger.quarantine_deposit(50_000, "외부 입금 의심")
    assert ledger.strategy_cash() == 100_000
    assert ledger.buy_budget(broker_cash_buying_power=150_000, cash_reserve_krw=20_000) == 80_000
    assert ledger.unclassified_quarantine() == [(qid, 50_000)]
    assert ledger.excluded_external_cash_krw() == 50_000


def test_classified_dividend_joins_strategy_cash(ledger):
    qid = ledger.quarantine_deposit(1_500, "분배금?")
    ledger.classify(qid, "dividend")
    assert ledger.strategy_cash() == 101_500
    assert ledger.unclassified_quarantine() == []
    assert ledger.excluded_external_cash_krw() == 0
    with pytest.raises(LedgerError):
        ledger.classify(qid, "ignore")  # 두 번 분류 불가


def test_ignored_deposit_stays_excluded(ledger):
    qid = ledger.quarantine_deposit(30_000, "실수 입금")
    ledger.classify(qid, "ignore")
    assert ledger.strategy_cash() == 100_000
    assert ledger.excluded_external_cash_krw() == 30_000
    assert ledger.unclassified_quarantine() == []


def test_buy_budget_takes_minimum_and_reservation(ledger):
    assert ledger.buy_budget(broker_cash_buying_power=60_000, cash_reserve_krw=20_000) == 40_000
    assert ledger.buy_budget(100_000, 20_000, open_buy_reservation_krw=26_200) == 53_800
    assert ledger.buy_budget(10_000, 20_000) == 0  # 음수는 0


def test_unrealized_gain_does_not_increase_budget(ledger):
    ledger.record_fill("o1", "496080", "BUY", 3, 78_000, 12, 0, T)
    # 평가이익이 나도 예산은 현금 기준
    assert ledger.buy_budget(broker_cash_buying_power=21_988, cash_reserve_krw=20_000) == 1_988


def test_crash_mid_transaction_keeps_ledger_consistent(tmp_path):
    db = tmp_path / "crash.sqlite3"
    lg = Ledger.open(db)
    lg.ensure_initial(100_000)
    lg.record_fill("o1", "496080", "BUY", 1, 26_100, 4, 0, T)
    lg.close()
    # 다른 프로세스가 체결 반영 트랜잭션 도중(포지션 갱신 전) 강제 종료된다
    code = textwrap.dedent(
        f"""
        import os
        from toss_trader import ledger as L
        lg = L.Ledger.open({str(db)!r})
        def boom(*a, **k):
            os._exit(9)
        L.Ledger._apply_position = boom
        lg.record_fill("o1", "496080", "BUY", 2, 52_205, 8, 0, {T!r})
        """
    )
    proc = subprocess.run([sys.executable, "-c", code])
    assert proc.returncode == 9
    lg = Ledger.open(db)
    assert lg.position("496080").qty == 1
    assert lg.strategy_cash() == 100_000 - 26_104
    lg.check_invariant()
    # 재시작 후 같은 누적 체결이 다시 오면 정상 반영된다
    assert lg.record_fill("o1", "496080", "BUY", 2, 52_205, 8, 0, T)
    assert lg.position("496080").qty == 2
    lg.check_invariant()
    lg.close()


def test_exception_mid_transaction_rolls_back(ledger, monkeypatch):
    def fail(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(Ledger, "_apply_position", fail)
    with pytest.raises(RuntimeError):
        ledger.record_fill("o1", "496080", "BUY", 1, 26_100, 4, 0, T)
    assert ledger.conn.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == 0


def test_system_event_log(ledger):
    ledger.log_event("WARN", "TEST", "hello")
    row = ledger.conn.execute("SELECT level, code, message, created_at FROM system_events").fetchone()
    assert row[:3] == ("WARN", "TEST", "hello")
    assert row[3].endswith("+09:00")


# ---------------------------------------------------------------- property test

fill_step = st.tuples(
    st.sampled_from(["BUY", "SELL"]),
    st.integers(min_value=1, max_value=3),  # 수량
    st.integers(min_value=2_000, max_value=30_000).map(lambda p: p - p % 5),  # 가격
    st.integers(min_value=0, max_value=50),  # 수수료
    st.integers(min_value=0, max_value=20),  # 세금
    st.integers(min_value=1, max_value=3),  # 부분 체결 횟수
)


@settings(max_examples=60, deadline=None)
@given(steps=st.lists(fill_step, max_size=15), deposits=st.lists(st.integers(1, 5_000), max_size=3))
def test_ledger_invariant_property(tmp_path_factory, steps, deposits):
    lg = Ledger.open(tmp_path_factory.mktemp("prop") / "p.sqlite3")
    lg.ensure_initial(100_000)
    held = 0
    for i, (side, qty, price, fee, tax, parts) in enumerate(steps):
        if side == "SELL":
            qty = min(qty, held)
            if qty == 0:
                continue
        parts = min(parts, qty)
        cum_q = cum_amt = cum_fee = cum_tax = 0
        for k in range(1, parts + 1):
            cum_q = qty * k // parts
            cum_amt = cum_q * price
            cum_fee = fee * k // parts
            cum_tax = tax * k // parts if side == "SELL" else 0
            lg.record_fill(f"o{i}", "496080", side, cum_q, cum_amt, cum_fee, cum_tax, T)
            lg.record_fill(f"o{i}", "496080", side, cum_q, cum_amt, cum_fee, cum_tax, T)  # 중복
        held += qty if side == "BUY" else -qty
    for d in deposits:
        qid = lg.quarantine_deposit(d, "x")
        if d % 2:
            lg.classify(qid, "dividend")
    lg.check_invariant()
    pos = lg.position("496080")
    assert pos.qty == held
    assert pos.cost_basis_krw >= 0
    if held == 0:
        assert pos.cost_basis_krw == 0
    lg.close()
