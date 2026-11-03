"""`toss-trader check`: API 연결과 화이트리스트 후보 점검 (Task 2-7, 3절).

출력에는 계좌번호·토큰을 넣지 않는다. 계좌는 개수와 accountSeq 선택 결과만 보인다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from toss_trader.broker import ApiError, TossClient
from toss_trader.config import RiskConfig
from toss_trader.models import Account

DEFAULT_CANDIDATES = ("496080", "495050")
MAX_SPREAD_PCT = Decimal("0.2")


class AccountSelectionError(RuntimeError):
    pass


def select_account(accounts: list[Account], preferred_seq: int | None = None) -> Account:
    brokerage = [a for a in accounts if (a.account_type or "").upper() == "BROKERAGE"]
    if preferred_seq is not None:
        for a in brokerage:
            if a.account_seq == preferred_seq:
                return a
        raise AccountSelectionError(f"BROKERAGE 계좌 중 accountSeq={preferred_seq}가 없음")
    if not brokerage:
        raise AccountSelectionError("BROKERAGE 계좌가 없음")
    if len(brokerage) > 1:
        raise AccountSelectionError("BROKERAGE 계좌가 여러 개다. TOSS_ACCOUNT_SEQ로 전용 계좌를 지정하라")
    return brokerage[0]


@dataclass
class CandidateCheck:
    symbol: str
    name: str | None = None
    price: int | None = None
    traded_value: int | None = None
    security_type: str | None = None
    leverage_factor: Decimal | None = None
    warnings: list[str] = field(default_factory=list)
    trading_suspended: bool = False
    liquidation_trading: bool = False
    best_ask: int | None = None
    best_bid: int | None = None
    spread_pct: Decimal | None = None
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


@dataclass
class CheckReport:
    account_count: int = 0
    brokerage_account_seq: int | None = None
    holdings_count: int | None = None
    market_open_today: bool | None = None
    candidates: list[CandidateCheck] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    whitelist: set[str] = field(default_factory=set)  # 비어 있으면 모든 후보가 결과에 반영

    def counts(self, c: CandidateCheck) -> bool:
        """결과(통과/문제)에 반영되는 후보인지. 화이트리스트 밖 후보는 참고로만 보인다."""
        return not self.whitelist or c.symbol in self.whitelist

    @property
    def ok(self) -> bool:
        return not self.errors and all(c.ok for c in self.candidates if self.counts(c))


async def run_check(
    client: TossClient,
    symbols: list[str],
    risk: RiskConfig,
    *,
    today: date,
    preferred_account_seq: int | None = None,
) -> CheckReport:
    report = CheckReport(whitelist=set(risk.whitelist))
    try:
        accounts = await client.get_accounts()
        report.account_count = len(accounts)
        account = select_account(accounts, preferred_account_seq)
        report.brokerage_account_seq = account.account_seq
        client.account_seq = account.account_seq
        report.holdings_count = len(await client.get_holdings())
    except (ApiError, AccountSelectionError) as e:
        report.errors.append(f"계좌: {e}")

    try:
        days = await client.get_market_calendar("KR")
        report.market_open_today = next((d.is_open for d in days if d.date == today), None)
        if report.market_open_today is None:
            report.errors.append("장 운영 정보에 오늘 날짜가 없음")
    except (ApiError, ValueError, KeyError, TypeError) as e:  # 응답 형식이 달라도 나머지 점검은 계속한다
        report.errors.append(f"장 운영 정보: {type(e).__name__}: {e}")

    prices: dict[str, int] = {}
    traded: dict[str, int | None] = {}
    try:
        for p in await client.get_prices(symbols):
            prices[p.symbol] = p.price
            traded[p.symbol] = p.traded_value
    except ApiError as e:
        report.errors.append(f"현재가: {e}")

    for symbol in symbols:
        c = CandidateCheck(symbol=symbol, price=prices.get(symbol), traded_value=traded.get(symbol))
        try:
            info = await client.get_stock(symbol)
            c.name = info.name
            c.security_type = info.security_type
            c.leverage_factor = info.leverage_factor
            c.trading_suspended = info.trading_suspended
            c.liquidation_trading = info.liquidation_trading
            c.warnings = [w.message or w.type or "?" for w in await client.get_warnings(symbol)]
            ob = await client.get_orderbook(symbol)
            c.best_ask, c.best_bid, c.spread_pct = ob.best_ask, ob.best_bid, ob.spread_pct
        except ApiError as e:
            c.problems.append(f"조회 실패: {e}")
        _evaluate(c, risk)
        report.candidates.append(c)
    return report


def _evaluate(c: CandidateCheck, risk: RiskConfig) -> None:
    if c.price is None:
        c.problems.append("현재가 없음")
    if c.security_type not in risk.allowed_security_types:
        c.problems.append(f"securityType={c.security_type} (허용: {risk.allowed_security_types})")
    if c.leverage_factor not in risk.allowed_leverage_factor:
        c.problems.append(f"leverageFactor={c.leverage_factor} (레버리지/인버스 불가)")
    if c.warnings:
        c.problems.append(f"매수 유의사항: {', '.join(c.warnings)}")
    if c.trading_suspended:
        c.problems.append("거래정지")
    if c.liquidation_trading:
        c.problems.append("정리매매")
    if c.spread_pct is None:
        c.problems.append("호가 없음")
    elif c.spread_pct > MAX_SPREAD_PCT:
        c.problems.append(f"호가 스프레드 {c.spread_pct}% > {MAX_SPREAD_PCT}%")
    budget = risk.initial_capital_krw - risk.cash_reserve_krw
    if c.price is not None and c.price > budget:
        c.problems.append(f"1주 가격 {c.price:,}원이 매수 예산 {budget:,}원 초과")


def _fmt(v: object) -> str:
    if v is None:
        return "-"
    if isinstance(v, int) and not isinstance(v, bool):
        return f"{v:,}"
    return str(v)


def render_check(report: CheckReport) -> str:
    lines = [
        "[toss-trader check]",
        f"계좌 수: {report.account_count}  선택된 BROKERAGE accountSeq: {_fmt(report.brokerage_account_seq)}",
        f"보유 종목 수: {_fmt(report.holdings_count)}",
        f"오늘 국내 장 운영: {_fmt(report.market_open_today)}",
        "",
    ]
    for c in report.candidates:
        mark = "OK " if c.ok else "NG "
        note = "" if report.counts(c) else "  (참고: 화이트리스트 밖 후보 — 결과에 반영 안 함)"
        lines.append(f"{mark} {c.symbol} {c.name or ''}".rstrip() + note)
        lines.append(
            f"    현재가 {_fmt(c.price)} · 거래대금 {_fmt(c.traded_value)} · securityType {_fmt(c.security_type)}"
            f" · leverageFactor {_fmt(c.leverage_factor)}"
        )
        lines.append(
            f"    호가 매도 {_fmt(c.best_ask)} / 매수 {_fmt(c.best_bid)} · 스프레드 {_fmt(c.spread_pct)}%"
            f" · 유의사항 {', '.join(c.warnings) or '없음'}"
        )
        for p in c.problems:
            lines.append(f"    ! {p}")
    for e in report.errors:
        lines.append(f"! {e}")
    lines.append("")
    lines.append("결과: " + ("통과 — 화이트리스트 적용 전 사용자가 최종 승인하세요" if report.ok else "문제 있음"))
    return "\n".join(lines)
