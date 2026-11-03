import itertools
from datetime import date, datetime
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

from toss_trader.auth import TokenCache
from toss_trader.broker import TossClient
from toss_trader.checks import AccountSelectionError, render_check, run_check, select_account
from toss_trader.config import RiskConfig
from toss_trader.models import Account

KST = ZoneInfo("Asia/Seoul")


@pytest.fixture
async def client(tmp_path, clock, base_url):
    http = httpx.AsyncClient(base_url=base_url)
    cache = TokenCache(tmp_path / "token.json", "cid", "csecret", http, now=clock)
    yield TossClient(
        http=http, token_cache=cache, clock=clock, wall_clock=clock, sleep=clock.sleep,
        now_kst=lambda: datetime(2026, 11, 2, 10, 0, tzinfo=KST), jitter=lambda: 0.0,
    )
    await http.aclose()


def _mock_api(mock, base_url, *, security_type="ETF", leverage=None, warnings=(), is_open=True):
    issued = itertools.count(1)
    mock.post(f"{base_url}/oauth2/token").mock(
        side_effect=lambda r: httpx.Response(200, json={"access_token": f"secret-tok-{next(issued)}", "expires_in": 86400})
    )
    mock.get(f"{base_url}/api/v1/accounts").mock(
        return_value=httpx.Response(200, json={"result": [
            {"accountSeq": 17, "accountType": "BROKERAGE", "accountNo": "12345678901"},
            {"accountSeq": 18, "accountType": "PENSION", "accountNo": "99999999999"},
        ]})
    )
    mock.get(f"{base_url}/api/v1/holdings").mock(return_value=httpx.Response(200, json={"result": []}))
    mock.get(f"{base_url}/api/v1/prices").mock(
        return_value=httpx.Response(200, json={"result": [{"symbol": "496080", "price": "26105", "tradedValue": "5200000000"}]})
    )
    mock.get(f"{base_url}/api/v1/stocks").mock(
        return_value=httpx.Response(200, json={"result": [
            {"symbol": "496080", "name": "TIGER 코리아밸류업", "securityType": security_type, "leverageFactor": leverage}
        ]})
    )
    mock.get(f"{base_url}/api/v1/stocks/496080/warnings").mock(
        return_value=httpx.Response(200, json={"result": list(warnings)})
    )
    mock.get(f"{base_url}/api/v1/orderbook").mock(
        return_value=httpx.Response(200, json={"result": {
            "symbol": "496080",
            "asks": [{"price": 26110, "quantity": 100}, {"price": 26115, "quantity": 50}],
            "bids": [{"price": 26105, "quantity": 80}],
        }})
    )
    mock.get(f"{base_url}/api/v1/market-calendar/KR").mock(
        return_value=httpx.Response(200, json={"result": {
            "previousBusinessDay": kr_day("2026-10-30"),
            "today": kr_day("2026-11-02", is_open),
            "nextBusinessDay": kr_day("2026-11-03"),
        }})
    )


def kr_day(d: str, is_open: bool = True) -> dict:
    """스펙 형식의 하루 (휴장일은 integrated가 null)."""
    regular = {"startTime": f"{d}T09:00:00+09:00", "singlePriceAuctionStartTime": f"{d}T15:20:00+09:00",
               "endTime": f"{d}T15:30:00+09:00"}
    return {"date": d, "integrated": {"preMarket": None, "regularMarket": regular, "afterMarket": None} if is_open else None}


async def test_check_passes_for_plain_etf(client, base_url):
    with respx.mock() as mock:
        _mock_api(mock, base_url)
        report = await run_check(client, ["496080"], RiskConfig(), today=date(2026, 11, 2))
    assert report.ok
    assert report.account_count == 2
    assert report.brokerage_account_seq == 17
    assert report.holdings_count == 0
    c = report.candidates[0]
    assert (c.price, c.best_ask, c.best_bid) == (26105, 26110, 26105)
    assert c.ok and c.problems == []
    assert report.market_open_today is True
    text = render_check(report)
    assert "secret-tok" not in text
    assert "12345678901" not in text and "99999999999" not in text
    assert "496080" in text


@pytest.mark.parametrize(
    ("kwargs", "problem"),
    [
        ({"security_type": "STOCK"}, "securityType"),
        ({"leverage": "2.0"}, "leverageFactor"),
        ({"warnings": [{"type": "INVESTMENT_WARNING", "message": "투자경고"}]}, "유의사항"),
    ],
)
async def test_check_flags_problems(client, base_url, kwargs, problem):
    with respx.mock() as mock:
        _mock_api(mock, base_url, **kwargs)
        report = await run_check(client, ["496080"], RiskConfig(), today=date(2026, 11, 2))
    assert not report.ok
    assert any(problem in p for p in report.candidates[0].problems)


async def test_market_calendar_parses_spec_shape(client, base_url):
    with respx.mock() as mock:
        _mock_api(mock, base_url, is_open=False)
        days = await client.get_market_calendar("KR")
        report = await run_check(client, ["496080"], RiskConfig(), today=date(2026, 11, 2))
    assert [(d.date, d.is_open) for d in days] == [
        (date(2026, 10, 30), True), (date(2026, 11, 2), False), (date(2026, 11, 3), True)]
    assert days[0].close_time == datetime(2026, 10, 30, 15, 30, tzinfo=KST)
    assert report.market_open_today is False and report.errors == []


async def test_check_continues_when_calendar_shape_is_unexpected(client, base_url):
    with respx.mock() as mock:
        _mock_api(mock, base_url)
        mock.get(f"{base_url}/api/v1/market-calendar/KR").mock(
            return_value=httpx.Response(200, json={"result": {"today": {"integrated": None}}}))
        report = await run_check(client, ["496080"], RiskConfig(), today=date(2026, 11, 2))
    assert any(e.startswith("장 운영 정보") for e in report.errors)
    assert report.candidates[0].price == 26105  # 뒤 점검은 그대로 진행


def test_select_account_prefers_configured_seq():
    accounts = [Account(accountSeq=1, accountType="BROKERAGE"), Account(accountSeq=2, accountType="BROKERAGE")]
    assert select_account(accounts, preferred_seq=2).account_seq == 2
    with pytest.raises(AccountSelectionError):
        select_account(accounts)  # 여러 개면 명시해야 함
    with pytest.raises(AccountSelectionError):
        select_account(accounts, preferred_seq=3)
    with pytest.raises(AccountSelectionError):
        select_account([Account(accountSeq=5, accountType="PENSION")])


def test_non_whitelisted_candidate_is_reference_only():
    from toss_trader.checks import CandidateCheck, CheckReport

    ok = CandidateCheck(symbol="496080", price=25_395)
    spread = CandidateCheck(symbol="495050", price=25_460, problems=["호가 스프레드 0.2163% > 0.2%"])
    report = CheckReport(candidates=[ok, spread], whitelist={"496080"})
    assert report.ok  # 화이트리스트(496080)만 결과에 반영
    text = render_check(report)
    assert "NG  495050" in text and "참고: 화이트리스트 밖 후보" in text and "결과: 통과" in text
    ok.problems.append("x")
    assert not report.ok
