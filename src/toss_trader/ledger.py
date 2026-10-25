"""전략 전용 원장 (계획서 7.1, 8절, Task 3).

- SQLite(WAL). 원장 테이블은 추가만 한다(UPDATE/DELETE는 트리거로 차단).
- `positions`·`daily_risk`·`order_intents`·`broker_orders`·`alerts`는 상태를 갖는 투영/작업 테이블이다.
- 체결은 주문별 **누적값**으로 받아, 누적 수량이 늘어날 때만 차분을 반영한다.
  같은 누적값이 다시 오면 UNIQUE 제약으로 무시된다.
- 체결 반영과 포지션 갱신은 한 트랜잭션이다. 도중에 프로세스가 죽어도 둘 다 반영되지 않는다.

불변식: 현금 + 보유원가 = 초기금 + 실현손익 − 비용(수수료·세금) + 분류된 입금
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Literal

from toss_trader.logsetup import get_logger

log = get_logger(__name__)

KST_NOW_SQL = "(strftime('%Y-%m-%dT%H:%M:%S', 'now', '+9 hours') || '+09:00')"

APPEND_ONLY_TABLES = (
    "capital_events",
    "capital_classifications",
    "fills",
    "evidence_dossiers",
    "signals",
    "system_events",
    "reconciliation_runs",
    "news_items",
    "news_assessments",
    "forecasts",
)

_MIGRATION_1 = f"""
CREATE TABLE capital_events (
    id INTEGER PRIMARY KEY,
    type TEXT NOT NULL CHECK (type IN ('INITIAL','QUARANTINED_DEPOSIT','DIVIDEND','ADJUSTMENT')),
    amount_krw INTEGER NOT NULL,
    ref_id INTEGER REFERENCES capital_events(id),
    note TEXT,
    created_at TEXT NOT NULL DEFAULT {KST_NOW_SQL}
);
CREATE UNIQUE INDEX capital_events_one_initial ON capital_events(type) WHERE type = 'INITIAL';

CREATE TABLE capital_classifications (
    event_id INTEGER PRIMARY KEY REFERENCES capital_events(id),
    classification TEXT NOT NULL CHECK (classification IN ('dividend','ignore')),
    created_at TEXT NOT NULL DEFAULT {KST_NOW_SQL}
);

CREATE TABLE market_snapshots (
    date TEXT PRIMARY KEY,
    kospi TEXT, kospi_ma60 TEXT, flow_5d TEXT, flow_p10 TEXT, spy_ret TEXT,
    usdkrw TEXT, vol20 TEXT, vol_p90 TEXT,
    raw_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT {KST_NOW_SQL}
);

CREATE TABLE news_items (
    news_id TEXT PRIMARY KEY,
    keyword TEXT, title TEXT NOT NULL, description TEXT, url TEXT NOT NULL UNIQUE,
    published_at TEXT, collected_at TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT {KST_NOW_SQL}
);

CREATE TABLE news_assessments (
    id INTEGER PRIMARY KEY,
    run_at TEXT NOT NULL, model TEXT, market_risk TEXT, drivers_json TEXT, input_ids_json TEXT,
    status TEXT NOT NULL, summary TEXT, usage_json TEXT, raw_output TEXT,
    created_at TEXT NOT NULL DEFAULT {KST_NOW_SQL}
);

CREATE TABLE forecasts (
    id INTEGER PRIMARY KEY,
    run_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'OK', model_size TEXT, weights_hash TEXT,
    horizon INTEGER, quantiles_json TEXT, input_hash TEXT, error TEXT,
    created_at TEXT NOT NULL DEFAULT {KST_NOW_SQL}
);

CREATE TABLE evidence_dossiers (
    id INTEGER PRIMARY KEY,
    decided_at TEXT NOT NULL, strategy_version TEXT NOT NULL, symbol TEXT NOT NULL,
    decision TEXT NOT NULL, layers_json TEXT NOT NULL, reason_codes TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT {KST_NOW_SQL}
);

CREATE TABLE signals (
    id INTEGER PRIMARY KEY,
    dossier_id INTEGER REFERENCES evidence_dossiers(id),
    symbol TEXT NOT NULL, action TEXT NOT NULL, reason TEXT,
    created_at TEXT NOT NULL DEFAULT {KST_NOW_SQL}
);

CREATE TABLE order_intents (
    intent_id TEXT PRIMARY KEY,
    signal_id INTEGER REFERENCES signals(id),
    symbol TEXT NOT NULL, side TEXT NOT NULL CHECK (side IN ('BUY','SELL')),
    qty INTEGER NOT NULL CHECK (qty > 0), limit_price INTEGER NOT NULL CHECK (limit_price > 0),
    client_order_id TEXT UNIQUE, attempt INTEGER NOT NULL DEFAULT 1,
    risk_result_json TEXT, state TEXT NOT NULL,
    approved_by TEXT, approved_at TEXT, submitted_at TEXT,
    created_at TEXT NOT NULL DEFAULT {KST_NOW_SQL},
    updated_at TEXT NOT NULL DEFAULT {KST_NOW_SQL}
);

CREATE TABLE broker_orders (
    order_id TEXT PRIMARY KEY,
    intent_id TEXT REFERENCES order_intents(intent_id),
    parent_order_id TEXT, status TEXT, raw_json TEXT, last_synced_at TEXT,
    created_at TEXT NOT NULL DEFAULT {KST_NOW_SQL}
);

CREATE TABLE fills (
    id INTEGER PRIMARY KEY,
    order_id TEXT NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL CHECK (side IN ('BUY','SELL')),
    filled_qty_cum INTEGER NOT NULL CHECK (filled_qty_cum > 0),
    avg_price TEXT, filled_amount INTEGER NOT NULL, commission INTEGER NOT NULL, tax INTEGER NOT NULL,
    qty_delta INTEGER NOT NULL, amount_delta INTEGER NOT NULL,
    commission_delta INTEGER NOT NULL, tax_delta INTEGER NOT NULL, realized_pnl_delta INTEGER NOT NULL,
    filled_at TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT {KST_NOW_SQL},
    UNIQUE (order_id, filled_qty_cum)
);

CREATE TABLE positions (
    symbol TEXT PRIMARY KEY,
    qty INTEGER NOT NULL CHECK (qty >= 0),
    cost_basis_krw INTEGER NOT NULL CHECK (cost_basis_krw >= 0),
    realized_pnl_krw INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT {KST_NOW_SQL},
    updated_at TEXT NOT NULL DEFAULT {KST_NOW_SQL}
);

CREATE TABLE daily_risk (
    date TEXT PRIMARY KEY,
    realized_pnl INTEGER NOT NULL DEFAULT 0, peak_equity INTEGER NOT NULL, equity INTEGER NOT NULL,
    halt_state TEXT NOT NULL DEFAULT 'NONE',
    created_at TEXT NOT NULL DEFAULT {KST_NOW_SQL},
    updated_at TEXT NOT NULL DEFAULT {KST_NOW_SQL}
);

CREATE TABLE reconciliation_runs (
    id INTEGER PRIMARY KEY,
    trigger TEXT NOT NULL, ok INTEGER NOT NULL, diffs_json TEXT,
    created_at TEXT NOT NULL DEFAULT {KST_NOW_SQL}
);

CREATE TABLE alerts (
    id INTEGER PRIMARY KEY,
    level TEXT NOT NULL, code TEXT NOT NULL, message TEXT NOT NULL, delivered_at TEXT,
    created_at TEXT NOT NULL DEFAULT {KST_NOW_SQL}
);

CREATE TABLE system_events (
    id INTEGER PRIMARY KEY,
    level TEXT NOT NULL, code TEXT NOT NULL, message TEXT,
    created_at TEXT NOT NULL DEFAULT {KST_NOW_SQL}
);
""" + "".join(
    f"""
CREATE TRIGGER {t}_no_update BEFORE UPDATE ON {t} BEGIN SELECT RAISE(ABORT, '{t} is append-only'); END;
CREATE TRIGGER {t}_no_delete BEFORE DELETE ON {t} BEGIN SELECT RAISE(ABORT, '{t} is append-only'); END;
"""
    for t in APPEND_ONLY_TABLES
)

_MIGRATION_2 = f"""
CREATE TABLE control_state (
    key TEXT PRIMARY KEY,
    value TEXT,
    updated_at TEXT NOT NULL DEFAULT {KST_NOW_SQL}
);
"""

MIGRATIONS: list[str] = [_MIGRATION_1, _MIGRATION_2]

Side = Literal["BUY", "SELL"]


class LedgerError(RuntimeError):
    pass


@dataclass(frozen=True)
class Position:
    symbol: str
    qty: int
    cost_basis_krw: int
    realized_pnl_krw: int


@dataclass(frozen=True)
class FillDelta:
    order_id: str
    symbol: str
    side: Side
    qty_delta: int
    amount_delta: int
    commission_delta: int
    tax_delta: int
    realized_pnl_delta: int


class Ledger:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    # ------------------------------------------------------------ 연결·마이그레이션

    @classmethod
    def open(cls, path: Path | str) -> Ledger:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, isolation_level=None, timeout=10, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=10000")
        ledger = cls(conn)
        ledger.migrate()
        return ledger

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """쓰기 트랜잭션. 예외가 나면 전부 되돌린다."""
        if self.conn.in_transaction:
            yield self.conn
            return
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    def schema_version(self) -> int:
        row = self.conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
        return row[0] or 0

    def migrate(self) -> None:
        self.conn.execute(
            f"CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, "
            f"applied_at TEXT NOT NULL DEFAULT {KST_NOW_SQL})"
        )
        current = self.schema_version()
        for version, sql in enumerate(MIGRATIONS, start=1):
            if version <= current:
                continue
            try:
                self.conn.executescript(
                    f"BEGIN IMMEDIATE;\n{sql}\nINSERT INTO schema_migrations(version) VALUES ({version});\nCOMMIT;"
                )
            except BaseException:
                if self.conn.in_transaction:
                    self.conn.execute("ROLLBACK")
                raise
            log.info("ledger_migrated", version=version)

    # ------------------------------------------------------------ 자본 이벤트

    def ensure_initial(self, amount_krw: int) -> None:
        with self.tx() as c:
            row = c.execute("SELECT amount_krw FROM capital_events WHERE type='INITIAL'").fetchone()
            if row is None:
                c.execute("INSERT INTO capital_events(type, amount_krw, note) VALUES ('INITIAL', ?, '최초 배정금')",
                          (amount_krw,))
            elif row[0] != amount_krw:
                raise LedgerError(f"초기금은 변경할 수 없다: 원장 {row[0]} ≠ 설정 {amount_krw}")

    def initial_capital(self) -> int:
        row = self.conn.execute("SELECT amount_krw FROM capital_events WHERE type='INITIAL'").fetchone()
        if row is None:
            raise LedgerError("INITIAL 이벤트가 없음")
        return row[0]

    def quarantine_deposit(self, amount_krw: int, note: str) -> int:
        if amount_krw <= 0:
            raise LedgerError("격리 금액은 양수여야 함")
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO capital_events(type, amount_krw, note) VALUES ('QUARANTINED_DEPOSIT', ?, ?)",
                (amount_krw, note),
            )
            self.log_event("WARN", "QUARANTINED_DEPOSIT", f"id={cur.lastrowid} amount={amount_krw}")
            return int(cur.lastrowid)

    def classify(self, event_id: int, classification: Literal["dividend", "ignore"]) -> None:
        if classification not in ("dividend", "ignore"):
            raise LedgerError(f"알 수 없는 분류: {classification}")
        with self.tx() as c:
            row = c.execute("SELECT type, amount_krw FROM capital_events WHERE id=?", (event_id,)).fetchone()
            if row is None or row[0] != "QUARANTINED_DEPOSIT":
                raise LedgerError(f"격리 입금 이벤트가 아님: {event_id}")
            if c.execute("SELECT 1 FROM capital_classifications WHERE event_id=?", (event_id,)).fetchone():
                raise LedgerError(f"이미 분류됨: {event_id}")
            c.execute("INSERT INTO capital_classifications(event_id, classification) VALUES (?, ?)",
                      (event_id, classification))
            if classification == "dividend":
                c.execute(
                    "INSERT INTO capital_events(type, amount_krw, ref_id, note) VALUES ('DIVIDEND', ?, ?, ?)",
                    (row[1], event_id, "사용자 분류: 분배금"),
                )
            self.log_event("INFO", "DEPOSIT_CLASSIFIED", f"id={event_id} as={classification}")

    def unclassified_quarantine(self) -> list[tuple[int, int]]:
        return [
            (r[0], r[1])
            for r in self.conn.execute(
                "SELECT e.id, e.amount_krw FROM capital_events e "
                "LEFT JOIN capital_classifications c ON c.event_id = e.id "
                "WHERE e.type='QUARANTINED_DEPOSIT' AND c.event_id IS NULL ORDER BY e.id"
            )
        ]

    def excluded_external_cash_krw(self) -> int:
        """브로커 현금에는 있지만 전략 현금이 아닌 금액(미분류·무시된 격리 입금)."""
        row = self.conn.execute(
            "SELECT COALESCE(SUM(e.amount_krw), 0) FROM capital_events e "
            "LEFT JOIN capital_classifications c ON c.event_id = e.id "
            "WHERE e.type='QUARANTINED_DEPOSIT' AND (c.classification IS NULL OR c.classification='ignore')"
        ).fetchone()
        return int(row[0])

    def _classified_capital_krw(self) -> int:
        row = self.conn.execute(
            "SELECT COALESCE(SUM(amount_krw), 0) FROM capital_events WHERE type IN ('DIVIDEND','ADJUSTMENT')"
        ).fetchone()
        return int(row[0])

    # ------------------------------------------------------------ 체결

    def record_fill(
        self,
        order_id: str,
        symbol: str,
        side: Side,
        filled_qty_cum: int,
        filled_amount_cum: int,
        commission_cum: int,
        tax_cum: int,
        filled_at: str,
        avg_price: Decimal | str | None = None,
    ) -> FillDelta | None:
        """주문별 누적 체결값을 반영한다. 새로 늘어난 부분이 없으면 None."""
        if side not in ("BUY", "SELL"):
            raise LedgerError(f"알 수 없는 방향: {side}")
        if filled_qty_cum <= 0:
            return None
        with self.tx() as c:
            prev = c.execute(
                "SELECT filled_qty_cum, filled_amount, commission, tax, symbol, side FROM fills "
                "WHERE order_id=? ORDER BY filled_qty_cum DESC LIMIT 1",
                (order_id,),
            ).fetchone()
            p_qty, p_amt, p_fee, p_tax = prev[:4] if prev else (0, 0, 0, 0)
            if prev and (prev[4] != symbol or prev[5] != side):
                raise LedgerError(f"주문 {order_id}의 종목·방향이 이전 체결과 다름")
            if filled_qty_cum <= p_qty:
                return None
            d_qty, d_amt = filled_qty_cum - p_qty, filled_amount_cum - p_amt
            d_fee, d_tax = commission_cum - p_fee, tax_cum - p_tax
            if d_amt <= 0 or d_fee < 0 or d_tax < 0:
                raise LedgerError(f"누적 체결값이 감소함: order={order_id}")
            realized = self._apply_position(c, symbol, side, d_qty, d_amt)
            c.execute(
                "INSERT INTO fills(order_id, symbol, side, filled_qty_cum, avg_price, filled_amount, commission, "
                "tax, qty_delta, amount_delta, commission_delta, tax_delta, realized_pnl_delta, filled_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (order_id, symbol, side, filled_qty_cum, None if avg_price is None else str(avg_price),
                 filled_amount_cum, commission_cum, tax_cum, d_qty, d_amt, d_fee, d_tax, realized, filled_at),
            )
            return FillDelta(order_id, symbol, side, d_qty, d_amt, d_fee, d_tax, realized)

    def _apply_position(self, c: sqlite3.Connection, symbol: str, side: Side, d_qty: int, d_amt: int) -> int:
        row = c.execute("SELECT qty, cost_basis_krw, realized_pnl_krw FROM positions WHERE symbol=?",
                        (symbol,)).fetchone()
        qty, cost, realized = row if row else (0, 0, 0)
        if side == "BUY":
            qty, cost, realized_delta = qty + d_qty, cost + d_amt, 0
        else:
            if d_qty > qty:
                raise LedgerError(f"보유({qty})보다 많이 매도할 수 없음: {d_qty}")
            sold_cost = cost if d_qty == qty else cost * d_qty // qty
            qty, cost = qty - d_qty, cost - sold_cost
            realized_delta = d_amt - sold_cost
        c.execute(
            f"INSERT INTO positions(symbol, qty, cost_basis_krw, realized_pnl_krw) VALUES (?,?,?,?) "
            f"ON CONFLICT(symbol) DO UPDATE SET qty=excluded.qty, cost_basis_krw=excluded.cost_basis_krw, "
            f"realized_pnl_krw=excluded.realized_pnl_krw, updated_at={KST_NOW_SQL}",
            (symbol, qty, cost, realized + realized_delta),
        )
        return realized_delta

    # ------------------------------------------------------------ 조회

    def position(self, symbol: str) -> Position:
        row = self.conn.execute(
            "SELECT qty, cost_basis_krw, realized_pnl_krw FROM positions WHERE symbol=?", (symbol,)
        ).fetchone()
        return Position(symbol, *(row or (0, 0, 0)))

    def positions(self) -> list[Position]:
        return [
            Position(*r)
            for r in self.conn.execute(
                "SELECT symbol, qty, cost_basis_krw, realized_pnl_krw FROM positions WHERE qty > 0 ORDER BY symbol"
            )
        ]

    def _fill_sums(self) -> tuple[int, int, int, int]:
        row = self.conn.execute(
            "SELECT COALESCE(SUM(CASE WHEN side='SELL' THEN amount_delta ELSE 0 END), 0),"
            "       COALESCE(SUM(CASE WHEN side='BUY' THEN amount_delta ELSE 0 END), 0),"
            "       COALESCE(SUM(commission_delta), 0), COALESCE(SUM(tax_delta), 0) FROM fills"
        ).fetchone()
        return int(row[0]), int(row[1]), int(row[2]), int(row[3])

    def total_costs_krw(self) -> int:
        _, _, fee, tax = self._fill_sums()
        return fee + tax

    def strategy_cash(self) -> int:
        """100,000 + Σ매도 − Σ매수 − Σ수수료 − Σ세금 + Σ분배금(사용자 분류)."""
        sells, buys, fee, tax = self._fill_sums()
        return self.initial_capital() + sells - buys - fee - tax + self._classified_capital_krw()

    def realized_pnl_net_on(self, day: date) -> int:
        """해당 일자(KST) 확정손익: 실현손익 − 그날의 수수료·세금."""
        row = self.conn.execute(
            "SELECT COALESCE(SUM(realized_pnl_delta - commission_delta - tax_delta), 0) FROM fills "
            "WHERE substr(filled_at, 1, 10) = ?",
            (day.isoformat(),),
        ).fetchone()
        return int(row[0])

    def buy_budget(
        self, broker_cash_buying_power: int, cash_reserve_krw: int, open_buy_reservation_krw: int = 0
    ) -> int:
        """min(전략현금 − 미체결 매수 예약금 − 예비금, 브로커 현금 매수가능 − 예비금). 음수면 0."""
        budget = min(
            self.strategy_cash() - open_buy_reservation_krw - cash_reserve_krw,
            broker_cash_buying_power - cash_reserve_krw,
        )
        return max(budget, 0)

    # ------------------------------------------------------------ 검증·감사

    def check_invariant(self) -> None:
        """원장 불변식과 포지션 투영의 일관성을 검사한다. 어긋나면 LedgerError."""
        rebuilt: dict[str, list[int]] = {}
        for symbol, side, d_qty, d_amt, realized in self.conn.execute(
            "SELECT symbol, side, qty_delta, amount_delta, realized_pnl_delta FROM fills ORDER BY id"
        ):
            q, cost, r = rebuilt.setdefault(symbol, [0, 0, 0])
            if side == "BUY":
                rebuilt[symbol] = [q + d_qty, cost + d_amt, r]
            else:
                sold = cost if d_qty == q else cost * d_qty // q
                rebuilt[symbol] = [q - d_qty, cost - sold, r + d_amt - sold]
        stored = {
            r[0]: list(r[1:])
            for r in self.conn.execute("SELECT symbol, qty, cost_basis_krw, realized_pnl_krw FROM positions")
        }
        for symbol in set(rebuilt) | set(stored):
            if rebuilt.get(symbol, [0, 0, 0]) != stored.get(symbol, [0, 0, 0]):
                raise LedgerError(f"포지션 불일치 {symbol}: 체결 재계산 {rebuilt.get(symbol)} ≠ 저장 {stored.get(symbol)}")
        cash = self.strategy_cash()
        cost_basis = sum(v[1] for v in stored.values())
        realized = sum(v[2] for v in stored.values())
        rhs = self.initial_capital() + realized - self.total_costs_krw() + self._classified_capital_krw()
        if cash + cost_basis != rhs:
            raise LedgerError(f"원장 불변식 위반: 현금 {cash} + 보유원가 {cost_basis} ≠ {rhs}")

    def get_state(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM control_state WHERE key=?", (key,)).fetchone()
        return row[0] if row and row[0] is not None else default

    def set_state(self, key: str, value: str | None) -> None:
        self.conn.execute(
            f"INSERT INTO control_state(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET "
            f"value=excluded.value, updated_at={KST_NOW_SQL}",
            (key, value),
        )

    def add_alert(self, level: str, code: str, message: str) -> int:
        cur = self.conn.execute("INSERT INTO alerts(level, code, message) VALUES (?,?,?)", (level, code, message))
        return int(cur.lastrowid)

    def log_event(self, level: str, code: str, message: str = "") -> None:
        self.conn.execute("INSERT INTO system_events(level, code, message) VALUES (?,?,?)", (level, code, message))

