import sys
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from test_execution import Harness  # noqa: E402

from toss_trader.reconciliation import PaperAccount, Reconciler  # noqa: E402
from toss_trader.risk import HaltState  # noqa: E402


@pytest.fixture
def h(tmp_path):
    return Harness(tmp_path)


def recon(h):
    return Reconciler(h.ledger, PaperAccount(h.paper), h.ex, commission_rate=Decimal("0.00015"), now=h.clock,
                      on_halt=lambda s, r: h.halts.append((s, r)))


async def buy_filled(h, qty=3):
    iid = h.intent(qty=qty)
    await h.ex.submit(h.approved(iid, qty=qty))
    h.paper.on_trade("496080", 26_000, qty)
    await h.drain()
    return iid


async def test_normal(h):
    await buy_filled(h)
    h.clock.t += timedelta(minutes=5)
    r = await recon(h).run("1455")
    assert r.ok and not r.diffs and not h.halts
    row = h.ledger.conn.execute("SELECT trigger, ok FROM reconciliation_runs").fetchone()
    assert row == ("1455", 1)


async def test_open_order_reservation_is_expected(h):
    iid = h.intent(qty=2)
    await h.ex.submit(h.approved(iid))
    h.clock.t += timedelta(minutes=5)
    assert (await recon(h).run("pre-order")).ok


async def test_fill_event_delay_within_grace_is_deferred_then_resolved(h):
    iid = h.intent(qty=3)
    await h.ex.submit(h.approved(iid, qty=3))
    h.paper.listeners.clear()  # 체결 이벤트가 아직 안 옴
    h.paper.on_trade("496080", 26_000, 3)
    # sync()가 REST로 따라잡으므로 지연이 있어도 결국 일치한다
    r = await recon(h).run("after-fill")
    assert r.ok and h.ledger.position("496080").qty == 3


async def test_fill_delay_unresolvable_within_grace_defers(h):
    iid = await buy_filled(h)

    class Lagging:  # 브로커는 보유 4주라는데 REST 주문 조회로는 설명이 안 되는 상태(30초 안)
        def __init__(self, inner):
            self.inner = inner

        async def holdings(self):
            return {"496080": 4}

        async def cash_buying_power(self):
            return await self.inner.cash_buying_power()

        async def open_orders(self):
            return []

    rc = recon(h)
    rc.account = Lagging(PaperAccount(h.paper))
    r = await rc.run("after-fill")
    assert r.deferred and not r.ok and not h.halts
    h.clock.t += timedelta(seconds=31)
    r = await rc.run("after-fill+30s")
    assert not r.deferred and h.halts[-1][0] is HaltState.HALT_BUY


async def test_manual_trade_halts_buy(h):
    await buy_filled(h)
    h.clock.t += timedelta(minutes=5)
    h.paper.holdings["496080"] -= 1  # 사용자가 앱에서 1주 수동 매도
    h.paper.cash += 26_000
    r = await recon(h).run("1520")
    assert not r.ok and h.halts[-1][0] is HaltState.HALT_BUY
    assert any(d["kind"] == "HOLDING_MISMATCH" for d in r.diffs)


async def test_external_deposit_quarantined_not_budgeted(h):
    h.paper.cash += 50_000
    r = await recon(h).run("start")
    assert r.ok and r.quarantined_krw == 50_000 and not h.halts
    assert h.ledger.strategy_cash() == 100_000
    assert h.ledger.unclassified_quarantine()[0][1] == 50_000
    r = await recon(h).run("start-again")  # 같은 입금을 두 번 격리하지 않는다
    assert r.ok and r.quarantined_krw == 0


async def test_small_cash_excess_within_tolerance_ignored(h):
    h.paper.cash += 1_000
    assert (await recon(h).run("x")).ok and not h.ledger.unclassified_quarantine()


async def test_unknown_order_halts_buy(h):
    await h.paper.place_order({"clientOrderId": "manual", "symbol": "496080", "side": "BUY", "orderType": "LIMIT",
                               "quantity": 1, "price": 25_000, "timeInForce": "DAY"})
    h.events.clear()
    r = await recon(h).run("start")
    assert not r.ok and h.halts[-1][0] is HaltState.HALT_BUY
    assert any(d["kind"] == "UNKNOWN_ORDER" for d in r.diffs)


async def test_unknown_holding_halts_buy(h):
    h.paper.holdings["005930"] = 1
    r = await recon(h).run("start")
    assert not r.ok and any(d["kind"] == "UNKNOWN_HOLDING" for d in r.diffs)
    assert h.halts[-1][0] is HaltState.HALT_BUY


async def test_cash_shortfall_halts_all(h):
    h.paper.cash -= 5_000
    r = await recon(h).run("start")
    assert not r.ok and h.halts[-1][0] is HaltState.HALT_ALL
    assert h.ledger.conn.execute("SELECT COUNT(*) FROM alerts WHERE code='RECONCILIATION_FAILED'").fetchone()[0] == 1


async def test_account_query_failure_fails_closed(h):
    class Broken:
        async def holdings(self):
            raise RuntimeError("API down")

    rc = recon(h)
    rc.account = Broken()
    r = await rc.run("start")
    assert not r.ok and h.halts[-1][0] is HaltState.HALT_BUY
